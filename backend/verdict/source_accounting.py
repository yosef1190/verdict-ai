"""One ledger for retrieval, analysis, deduplication and evidence accounting."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict, dataclass, field
from urllib.parse import urlparse

from .models import Source
from .search import dedupe_key

TYPES = ("manufacturer", "retailer", "expert", "customer", "community", "news", "unknown")
INDEPENDENT = {"expert", "customer", "community", "news"}
MATCHED = {"exact", "product"}
_EXPERT = ("rtings.com", "notebookcheck.net", "theverge.com", "cnet.com", "pcmag.com",
           "techradar.com", "tomshardware.com", "wirecutter.com", "macworld.com",
           "arstechnica.com", "techpowerup.com", "engadget.com", "consumerreports.org",
           "anandtech.com", "whathifi.com", "trustedreviews.com", "reviewed.usatoday.com",
           "wired.com", "zdnet.com", "tomsguide.com", "digitaltrends.com",
           "androidcentral.com", "appleinsider.com")
_COMMUNITY = ("reddit.com", "forums.macrumors.com", "discussions.apple.com", "head-fi.org",
              "avforums.com", "quora.com", "stackexchange.com", "slickdeals.net",
              "forum.xda-developers.com")
_RETAIL = ("bestbuy.com", "walmart.com", "target.com", "newegg.com", "ebay.com", "amazon.com",
           "bhphotovideo.com", "etsy.com", "temu.com", "aliexpress.com")
_NEWS = ("macrumors.com", "9to5mac.com", "reuters.com", "apnews.com", "bloomberg.com",
         "nytimes.com", "xda-developers.com")


def normalized(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text or "").casefold().split())


def source_excerpt(text: str, identity: str, brand: str = "") -> str:
    """Select a short, literal passage without publishing obvious secrets or email addresses."""
    brand_terms = set(re.findall(r"[a-z0-9]+", normalized(brand)))
    terms = {w for w in re.findall(r"[a-z0-9]+", normalized(identity))
             if (len(w) >= 4 or (len(w) >= 2 and any(c.isdigit() for c in w)))
             and w not in brand_terms
             and w not in {"with", "inch", "model", "review", "product", "storage", "memory", "core"}}
    if not terms:
        return ""
    for passage in re.split(r"(?<=[.!?])\s+|\n+", text):
        passage = " ".join(passage.split())
        if (35 <= len(passage) <= 350 and
                not re.search(r"\b(?:sk|op|ox|nv|ai)-[\w-]{12,}\b|[\w.+-]+@[\w.-]+\.[a-z]{2,}|Bearer\s+\S+", passage, re.I) and
                terms.intersection(re.findall(r"[a-z0-9]+", normalized(passage)))):
            return passage
    return ""


def domain(url: str) -> str:
    host = (urlparse(url).hostname or "").lower().removeprefix("www.")
    parts = host.split(".")
    size = 3 if ".".join(parts[-2:]) in {"co.uk", "com.au", "co.jp", "co.in"} else 2
    return ".".join(parts[-size:])


def _host_in(host: str, names: tuple[str, ...]) -> bool:
    return any(host == name or host.endswith("." + name) for name in names)


def source_type(url: str, title: str, content: str, brand: str) -> str:
    """Identify publisher role independently of fetch/extraction status.

    A known host supplies a role hint; content and claim checks determine use.
    """
    host = (urlparse(url).hostname or "").lower()
    path = urlparse(url).path.casefold()
    text = normalized(title + " " + content[:5000])
    brand_domain = re.sub(r"[^a-z0-9]", "", brand.casefold()) + ".com"
    if _host_in(host, _COMMUNITY):
        return "community"
    if _host_in(host, ("trustpilot.com", "reevoo.com")) and re.search(r"/reviews?/", path):
        return "customer"
    if brand and _host_in(host, (brand_domain,)):
        return "manufacturer"
    if _host_in(host, _RETAIL) or re.search(r"(^|\.)amazon\.(co\.uk|de|ca|com\.au)$", host):
        return "customer" if re.search(r"/(product-reviews|customer-reviews|reviews)/", path) else "retailer"
    review_title = re.search(r"\b(review|tested|testing|benchmark|hands.on)\b", normalized(title))
    first_hand = re.search(r"\b(?:we tested|i tested|our tests?|my testing|through its paces)\b", text)
    review_path = bool(re.search(r"review", path))
    if (_host_in(host, _EXPERT + _NEWS) and
            (review_title or (review_path and first_hand))):
        return "expert"
    if _host_in(host, _NEWS) or _host_in(host, _EXPERT):
        return "news"
    return "unknown"


def product_match(title: str, content: str, identity: str, primary_title: str = "") -> str:
    """Match model and configuration separately. Ambiguity never becomes exact."""
    wanted = normalized(identity + " " + primary_title)
    heading = normalized(title)
    body = normalized(content[:7000])
    patterns = (
        r"\bmacbook (?:air|pro)\b", r"\bm\d+(?:\s+(?:pro|max|ultra))?\b",
        r"\b\d{2}(?:[ -]inch|\s*\")", r"\b\d+\s*(?:gb|tb)\b",
        r"\b(?:nano.texture|standard display)\b",
    )
    def tokens(pattern: str, value: str) -> set[str]:
        return {re.sub(r"[\s-]+", "", x) for x in re.findall(pattern, value)}
    groups = [tokens(p, wanted) for p in patterns]
    # General products also need a distinctive model identifier where present.
    codes = set(re.findall(r"\b[a-z]{1,5}-?\d{2,}[a-z0-9]*\b", wanted))
    if codes:
        groups.append({c.replace("-", "") for c in codes})
    if not any(groups):
        words = {w for w in re.findall(r"[a-z0-9]+", normalized(identity)) if len(w) > 3}
        if not words or not words.issubset(set(re.findall(r"[a-z0-9]+", heading + " " + body))):
            return "uncertain"
        return "product"
    base = groups[:3] if "macbook" in wanted else [groups[-1]] if codes else groups[:2]
    observed = []
    for pattern in patterns:
        observed.append(tokens(pattern, heading) or tokens(pattern, body))
    if codes:
        compact = re.sub(r"(?<=\w)-(?=\w)", "", heading + " " + body)
        observed.append({c.replace("-", "") for c in codes if c.replace("-", "") in compact})
    if any(a and b and not a.intersection(b) for a, b in zip(groups, observed)):
        return "mismatch"
    missing = [i for i, (a, b) in enumerate(zip(groups, observed)) if a and not a.issubset(b)]
    if "macbook" in wanted:
        if any(i in (0, 1) for i in missing):
            return "family" if groups[0].intersection(observed[0]) else "uncertain"
        # A roundup or a passing mention cannot establish the reviewed model.
        # Require the model in the heading or near the start of the page.
        family = next((name for name in ("macbook pro", "macbook air")
                       if name.replace(" ", "") in groups[0]), "")
        chip = next(iter(sorted(groups[1].intersection(observed[1]))), "")
        chip = re.sub(r"(?<=\d)(pro|max|ultra)$", r" \1", chip)
        lead = heading + " " + body[:800]
        separator = r"[\s(),:–—-]+"
        descriptor = r"(?:\d{2}[ -]inch|\d{2}|20\d{2}|with|apple|laptop|chip)"
        between = r"(?:" + separator + descriptor + r"){0,4}" + separator
        if not family or not chip or not re.search(
                r"\b(?:" + re.escape(family) + between + re.escape(chip) + r"|" +
                re.escape(chip) + between + re.escape(family) + r")\b", lead):
            return "uncertain"
        if any(groups[2:]) and not missing:
            # All configuration markers must occur near the named model.
            windows = [lead[max(0, m.start() - 100):m.end() + 450]
                       for m in re.finditer(re.escape(family), lead)]
            if not any(all(not group or group.issubset(tokens(pattern, window))
                           for pattern, group in zip(patterns[2:], groups[2:]))
                       for window in windows):
                return "product"
        return "product" if missing or not any(groups[2:]) else "exact"
    if missing:
        return "family" if any(a.intersection(b) for a, b in zip(base, observed)) else "uncertain"
    return "exact" if any(groups[2:4]) else "product"


@dataclass
class SourceRecord:
    id: int
    url: str
    title: str
    source_type: str
    primary: bool = False
    accessible: bool | None = None
    retrieved: bool = False
    analyzed: bool = False
    usable: bool = False
    independent_evidence: bool = False
    match: str = "uncertain"
    duplicate_of: int | None = None
    retrieval_error: str = ""
    extraction_error: str = ""
    analysis_error: str = ""
    analysis_status: str = "not_attempted"
    verification_status: str = "not_attempted"
    verification_error: str = ""
    unverified_excerpt: str = ""
    rejection_reasons: dict[str, int] = field(default_factory=dict)
    fetched_url: str = ""
    text: str = field(default="", repr=False)

    def public(self) -> dict:
        data = asdict(self)
        data.pop("text")
        data["domain"] = domain(self.fetched_url or self.url)
        return data


class SourceLedger:
    def __init__(self, identity: str, brand: str = "", primary_title: str = ""):
        self.identity, self.brand, self.primary_title = identity, brand, primary_title
        self.records: list[SourceRecord] = []
        self._keys: dict[str, SourceRecord] = {}

    def discover(self, url: str, title: str, *, primary: bool = False) -> SourceRecord:
        key = dedupe_key(url)
        if key in self._keys:
            return self._keys[key]
        record = SourceRecord(len(self.records) + 1, url, title,
                              source_type(url, title, "", self.brand), primary=primary)
        self.records.append(record)
        self._keys[key] = record
        return record

    def get(self, url: str) -> SourceRecord | None:
        key = dedupe_key(url)
        return self._keys.get(key) or next(
            (r for r in self.records if r.fetched_url and dedupe_key(r.fetched_url) == key), None)

    def retrieved(self, record: SourceRecord, source: Source) -> None:
        record.accessible = True
        record.retrieved = True
        record.fetched_url = source.url
        record.title = source.title or record.title
        record.text = source.text
        record.source_type = source_type(source.url, record.title, source.text, self.brand)
        record.match = "exact" if record.primary else product_match(
            record.title, record.text, self.identity, self.primary_title)
        record.unverified_excerpt = source_excerpt(record.text, self.identity, self.brand) if record.match in MATCHED else ""

    def retrieval_failed(self, record: SourceRecord, error: Exception, *, extraction: bool = False) -> None:
        if extraction:
            record.accessible = record.retrieved = True
            record.extraction_error = "No readable page content"
            return
        status = re.search(r"target status (\d{3})", str(error), re.I)
        if status:
            record.accessible = 200 <= int(status[1]) < 400
        record.retrieval_error = "Provider could not retrieve page"

    def deduplicate(self) -> None:
        seen: list[tuple[SourceRecord, set[tuple[str, ...]]]] = []
        urls: dict[str, int] = {}
        for r in self.records:
            r.duplicate_of = None
        # Prefer analyzed copies, so an unprocessed syndicated page cannot hide
        # the copy that was actually examined.
        for r in sorted(self.records, key=lambda r: (not r.primary, not r.analyzed, r.id)):
            if not r.retrieved:
                continue
            key = dedupe_key(r.fetched_url or r.url)
            words = re.findall(r"\w+", normalized(r.text))
            shingles = set(zip(*(words[i:] for i in range(5)))) if len(words) >= 20 else set()
            if key in urls:
                r.duplicate_of = urls[key]
            elif shingles:
                for other, previous in seen:
                    overlap = len(shingles & previous)
                    if overlap >= min(30, min(len(shingles), len(previous))) and (overlap / len(shingles | previous) >= .72 or
                                          overlap / min(len(shingles), len(previous)) >= .88):
                        r.duplicate_of = other.id
                        break
            if r.duplicate_of is None:
                urls[key] = r.id
                if shingles:
                    seen.append((r, shingles))

    def counts(self) -> dict:
        usable = [r for r in self.records if r.usable]
        independent = [r for r in usable if r.source_type in INDEPENDENT
                       and r.independent_evidence and not r.primary]
        return {
            "discovered": len(self.records), "accessible": sum(r.accessible is True for r in self.records),
            "retrieved": sum(r.retrieved for r in self.records),
            "analyzed": sum(r.analyzed for r in self.records), "usable": len(usable),
            "independent_domains": len({domain(r.fetched_url or r.url) for r in independent}),
            "expert_domains": len({domain(r.fetched_url or r.url) for r in independent if r.source_type == "expert"}),
            "customer_community": sum(r.source_type in {"customer", "community"} for r in independent),
            "exact_matches": sum(r.retrieved and r.match == "exact" and r.duplicate_of is None for r in self.records),
            "usable_exact_matches": sum(r.match == "exact" for r in usable),
            "duplicates": sum(r.duplicate_of is not None for r in self.records),
            "by_type": {kind: sum(r.source_type == kind for r in usable) for kind in TYPES},
        }

    def public(self) -> list[dict]:
        return [r.public() for r in self.records]
