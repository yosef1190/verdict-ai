"""Evidence classification, product identity matching, and report validation.

This module implements the credibility-verification layer the commercial product
needs:

  * Source classification into the eight required categories.
  * Exact product identity verification (reject unrelated products).
  * Claim-level evidence tracking with the four required statuses.
  * Pre-delivery report validation (citations, scores, limitations).

Everything here is deterministic: it never calls an LLM and never invents data.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

from .models import Source, SourceSummary
from .scoring import extract_scores

# ---------------------------------------------------------------------------
# Source classification
# ---------------------------------------------------------------------------

# Ordered most-reliable first. A host can match several; the earliest wins.
SOURCE_CLASSES: tuple[str, ...] = (
    "Independent laboratory testing",
    "Independent expert reviews",
    "Established technology publications",
    "Verified purchaser reviews",
    "Community discussions",
    "Manufacturer documentation",
    "Affiliate content",
    "Unverified content",
)

_LAB_HOSTS = (
    "consumerreports.org",
    "rtings.com",
    "anandtech.com",
    "tomshardware.com",
    "techpowerup.com",
    "notebookcheck.net",
    "wirecutter.com",
)

_EXPERT_HOSTS = (
    "cnet.com",
    "theverge.com",
    "engadget.com",
    "pcmag.com",
    "techradar.com",
    "whathifi.com",
    "trustedreviews.com",
    "reviewed.usatoday.com",
)

_TECH_PUB_HOSTS = (
    "arstechnica.com",
    "wired.com",
    "zdnet.com",
    "tomsguide.com",
    "digitaltrends.com",
    "androidcentral.com",
    "9to5mac.com",
    "xda-developers.com",
    "macrumors.com",
)

_PURCHASER_HOSTS = (
    "amazon.",
    "bestbuy.com",
    "walmart.com",
    "target.com",
    "bhphotovideo.com",
    "newegg.com",
    "etsy.com",
    "trustpilot.com",
    "reevoo.com",
    "which.co.uk",
)

_COMMUNITY_HOSTS = (
    "reddit.com",
    "quora.com",
    "stackexchange.com",
    "slickdeals.net",
    "forums.macrumors.com",
    "avforums.com",
    "head-fi.org",
)

_AFFILIATE_MARKERS = (
    "/aff/",
    "?tag=",
    "/ref=",
    "affiliate",
    "utm_source=affiliate",
    "awin1.com",
    "shareasale.com",
    "impact.com",
)

RETAILER_HOSTS = (
    "amazon.",
    "bestbuy.com",
    "walmart.com",
    "target.com",
    "bhphotovideo.com",
    "newegg.com",
    "ebay.com",
    "etsy.com",
    "temu.com",
    "aliexpress.com",
)

INDEPENDENT_CLASSES: tuple[str, ...] = (
    "Independent laboratory testing",
    "Independent expert reviews",
    "Established technology publications",
    "Verified purchaser reviews",
    "Community discussions",
)

REQUIRED_REPORT_SECTIONS: tuple[str, ...] = (
    "01 — Snapshot",
    "02 — Evidence",
    "03 — Customer Voices",
    "04 — Verification",
    "05 — Cost and Value",
    "06 — Reliability and Safety",
    "07 — Product Fit",
    "08 — Final Decision",
    "09 — Evidence Base",
)

INCONCLUSIVE_PHRASE = (
    "There is insufficient reliable evidence to confidently evaluate this area."
)


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def _matches(host: str, hosts: tuple[str, ...]) -> bool:
    return any(marker in host for marker in hosts)


def classify_candidate(summary: SourceSummary, *, product_url: str = "") -> str:
    """Return one of SOURCE_CLASSES for a summarised source.

    Classification uses the URL host and a couple of cheap heuristics. It is
    intentionally conservative: anything unrecognised is "Unverified content",
    and a source on the product's own page is "Manufacturer documentation".
    """
    if summary.source_kind:
        return summary.source_kind
    url = (summary.url or "").lower()
    host = _host(url)

    if product_url and _same_host(host, product_url):
        # Only treat same-host sources as manufacturer documentation when the
        # product itself is NOT hosted on a retailer domain. Retailer pages
        # (listings, customer reviews) must be classified by their content so
        # that seller pages are never counted as independent evidence.
        product_host = _host(product_url)
        is_retailer_host = any(marker in product_host for marker in RETAILER_HOSTS)
        if not is_retailer_host:
            return "Manufacturer documentation"
        # On a retailer host, only the exact product page is treated as a
        # seller/retailer page (never as independent evidence).
        from .product import same_page

        if same_page(url, product_url):
            return "Unverified content"

    if any(marker in url for marker in _AFFILIATE_MARKERS):
        return "Affiliate content"

    if _matches(host, _LAB_HOSTS):
        return "Independent laboratory testing"
    if _matches(host, _EXPERT_HOSTS):
        return "Independent expert reviews"
    if _matches(host, _TECH_PUB_HOSTS):
        return "Established technology publications"
    if _matches(host, _PURCHASER_HOSTS):
        title = (summary.title or "").lower()
        if (
            "review" in title
            or "customer" in title
            or "rating" in title
            or "/reviews" in url
            or "/product-reviews" in url
        ):
            return "Verified purchaser reviews"
        return "Unverified content"
    if _matches(host, _COMMUNITY_HOSTS):
        return "Community discussions"

    # Anything we cannot identify is treated as unverified. In particular we do
    # NOT assume an unknown domain is the manufacturer: that would silently
    # promote marketing copy to a source class it has not earned.
    return "Unverified content"


def _same_host(host: str, product_url: str) -> bool:
    if not host or not product_url:
        return False
    product_host = _host(product_url)
    if not product_host:
        return False
    return host == product_host or host.endswith("." + product_host) or product_host.endswith("." + host)


SELLER = "Seller / retailer information"
CUSTOMER = "Customer reviews"
UNKNOWN = "Unverified content"
PROFESSIONAL = SOURCE_CLASSES[:3]
CUSTOMER_KINDS = ("Verified purchaser reviews", CUSTOMER, "Community discussions")


def _host_in(host: str, domains: tuple[str, ...]) -> bool:
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def source_domain(url: str) -> str:
    """Group common subdomains for conservative diversity counts."""
    parts = _host(url).split(".")
    if len(parts) < 2:
        return ".".join(parts)
    suffix = ".".join(parts[-2:])
    size = 3 if suffix in {"co.uk", "com.au", "co.nz", "co.jp", "co.in", "com.br"} else 2
    return ".".join(parts[-size:])


def annotate_source(
    summary: SourceSummary, source: Source, *, product_url: str, product_name: str
) -> SourceSummary:
    """Classify fetched content conservatively. A domain or search snippet alone
    cannot establish testing, customer experience, or a verified purchase.
    """
    host = _host(source.url).removeprefix("www.")
    text = f"{source.title} {source.text}".casefold()
    retailer = bool(re.search(
        r"(^|\.)(amazon\.(?:com|co\.uk|ca|de|fr|it|es|in|com\.au|co\.jp)|"
        r"bestbuy\.com|walmart\.com|target\.com|bhphotovideo\.com|newegg\.com|"
        r"ebay\.com|etsy\.com|temu\.com|aliexpress\.com)$", host,
    ))
    from .product import same_page
    primary = same_page(source.url, product_url) or (not retailer and _same_host(host, product_url))
    community = _host_in(host, _COMMUNITY_HOSTS)
    brand = re.findall(r"[a-z0-9]+", product_name.casefold())
    brand_host = bool(brand and _host_in(host, (brand[0] + ".com",)))
    review_page = bool(re.search(r"/(?:product-reviews|customer-reviews|reviews)/", urlparse(source.url).path, re.I))
    first_person = bool(re.search(r"\b(?:i (?:have|had|bought|used|own|owned|found|noticed|received|returned|tested)|my (?:unit|device|laptop|experience|battery|review)|we (?:tested|measured|found))\b", text))
    review_text = bool(re.search(r"\b(?:customer reviews|user reviews|verified purchase|verified buyer|reviewer|owner experience)\b", text))
    testing = bool(re.search(r"\b(?:we (?:tested|measured|benchmarked)|our (?:tests|testing|measurements)|benchmark(?:s|ed)?|test results|measured|lab testing)\b", text))
    editorial = bool(re.search(r"\b(?:review|hands.on|tested|testing|benchmark|verdict)\b", text))
    # Search snippets and failed fetches are always partial, regardless of host.
    if source.error or summary.error:
        kind = UNKNOWN
    elif primary or retailer:
        if retailer and review_page and review_text and first_person:
            kind = ("Verified purchaser reviews" if re.search(r"\bverified (?:purchase|buyer)\b", text) else CUSTOMER)
        else:
            kind = "Manufacturer documentation" if primary and brand_host and not retailer else SELLER
    elif brand_host:
        kind = "Manufacturer documentation"
    elif community and first_person:
        kind = "Community discussions"
    elif _host_in(host, _LAB_HOSTS) and testing:
        kind = "Independent laboratory testing"
    elif _host_in(host, _LAB_HOSTS + _EXPERT_HOSTS + _TECH_PUB_HOSTS) and editorial:
        kind = ("Independent expert reviews" if _host_in(host, _LAB_HOSTS + _EXPERT_HOSTS)
                else "Established technology publications")
    elif any(marker in source.url.casefold() for marker in _AFFILIATE_MARKERS):
        kind = "Affiliate content"
    else:
        kind = UNKNOWN

    check = verify_product_identity(product_name, source_title=source.title,
                                    source_summary=source.text[:6000])
    model_codes = re.findall(r"\b[a-z]{1,5}-?\d{2,}[a-z0-9]*\b", product_name.casefold())
    compact_text = re.sub(r"(?<=\w)-(?=\w)", "", text[:6000])
    if model_codes and not all(re.search(rf"\b{re.escape(code.replace('-', ''))}\b", compact_text)
                               for code in model_codes):
        check = IdentityCheck(False, 0, "Exact model code missing from source")
    # Explicitly distinguish the MacBook family, chip and size when both are given.
    # General token overlap can otherwise match a different configuration.
    wanted = product_name.casefold()
    observed = text[:1500]
    for pattern in (r"\bmacbook (?:air|pro)\b", r"\bm[1-9](?:\s+(?:pro|max|ultra))?\b",
                    r"\b(?:13|14|15|16)[ -]inch\b"):
        a = set(re.findall(pattern, wanted))
        b = set(re.findall(pattern, source.title.casefold())) or set(re.findall(pattern, observed))
        if "macbook" in wanted and a and not a.intersection(b):
            check = IdentityCheck(False, 0, "Different MacBook configuration")
            break
    match = "exact" if check.accepted else "uncertain"
    if primary:
        match = "primary"
    summary.source_kind = kind
    summary.identity_match = match
    summary.evidence_limit = ("Page could not be fully fetched" if source.error or summary.error else
                              "Product match uncertain" if match == "uncertain" else "")
    return summary


def classify_source(summary: SourceSummary, *, product_url: str = "") -> str:
    """Classify available content, without promoting a host or listing to proof."""
    if summary.source_kind:
        return summary.source_kind
    source = Source(url=summary.url, title=summary.title, text=summary.summary, error=summary.error)
    assessed = SourceSummary(summary.title, summary.url, summary.summary, error=summary.error)
    primary_title = summary.title if product_url and _same_host(_host(summary.url), product_url) else ""
    return annotate_source(assessed, source, product_url=product_url, product_name=primary_title).source_kind


# ---------------------------------------------------------------------------
# Product identity verification
# ---------------------------------------------------------------------------

_STOPWORDS = {
    "the", "and", "for", "with", "from", "this", "that", "plus", "pro", "max",
    "new", "series", "model", "edition", "pack", "set", "kit", "inch", "inches",
}


def _tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    return {word for word in words if len(word) > 2 and word not in _STOPWORDS}


def _model_numbers(text: str) -> set[str]:
    """Extract model-like tokens: e.g. A140A, B0GS5M96KD, X1000."""
    return {token.upper() for token in re.findall(r"\b[A-Z]{0,3}\d{2,}[A-Z0-9]*\b", text or "")}


@dataclass
class IdentityCheck:
    accepted: bool
    score: float
    reason: str
    matched_tokens: set[str] = field(default_factory=set)
    matched_models: set[str] = field(default_factory=set)


def verify_product_identity(
    product_name: str,
    *,
    source_title: str,
    source_summary: str = "",
    product_model: str = "",
    product_asin: str = "",
    threshold: float = 0.35,
) -> IdentityCheck:
    """Decide whether a source really discusses the product being researched.

    The product name tokens and any known model / ASIN are compared with the
    source title and summary. Unrelated products sharing a brand are rejected:
    e.g. an Anker charging-station review is not evidence about an Anker Nano
    charger.
    """
    text = f"{source_title} {source_summary}"
    if "macbook" in product_name.casefold():
        for pattern in (r"\bmacbook (?:air|pro)\b", r"\bm[1-9](?:\s+(?:pro|max|ultra))?\b",
                        r"\b(?:13|14|15|16)[ -]inch\b"):
            wanted = set(re.findall(pattern, product_name.casefold()))
            found = set(re.findall(pattern, source_title.casefold()))
            if wanted and found and not wanted.intersection(found):
                return IdentityCheck(False, 0.0, "Different MacBook configuration")
    source_tokens = _tokens(text)
    source_models = _model_numbers(f"{source_title} {source_summary}")
    product_tokens = _tokens(product_name)

    if product_asin and product_asin.upper() in text.upper():
        return IdentityCheck(True, 1.0, "ASIN matched in source", product_tokens, {product_asin.upper()})

    if product_model:
        wanted = _model_numbers(product_model)
        if wanted & source_models:
            return IdentityCheck(
                True, 1.0, "Model number matched in source",
                product_tokens, wanted & source_models,
            )

    if not product_tokens:
        return IdentityCheck(False, 0.0, "No identifiable product tokens")

    overlap = product_tokens & source_tokens
    score = len(overlap) / len(product_tokens) if product_tokens else 0.0

    if score >= threshold:
        return IdentityCheck(
            True, score,
            f"Product token overlap {score:.0%}",
            overlap, set(),
        )
    return IdentityCheck(
        False, score,
        f"Product token overlap only {score:.0%} (likely a different product)",
        overlap, set(),
    )


# ---------------------------------------------------------------------------
# Claim-level evidence tracking
# ---------------------------------------------------------------------------

CLAIM_VERIFIED = "VERIFIED"
CLAIM_MANUFACTURER = "MANUFACTURER CLAIM"
CLAIM_UNVERIFIED = "UNVERIFIED"
CLAIM_CONTRADICTED = "CONTRADICTED"


@dataclass
class ClaimEvidence:
    text: str
    source_url: str
    source_title: str
    source_type: str
    exact_product_match: bool
    status: str
    supporting_evidence: str = ""
    confidence: str = "medium"  # low | medium | high


# ---------------------------------------------------------------------------
# Report validation
# ---------------------------------------------------------------------------

_CITATION = re.compile(r"\[(\d{1,2})\]")


@dataclass
class ValidationResult:
    ok: bool
    problems: list[str] = field(default_factory=list)
    scores: dict[str, int | None] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"ok": self.ok, "problems": self.problems, "scores": self.scores}


def validate_report(
    markdown: str,
    summaries: list[SourceSummary],
    *,
    product_name: str = "",
    product_url: str = "",
    require_scores: bool = True,
) -> ValidationResult:
    """Run the automated pre-delivery checks from the spec.

    Checks that every citation points at a real collected source, that the
    overall score and three component scores are present and internally
    consistent, and that limitations are disclosed when evidence is thin.
    """
    problems: list[str] = []
    scores = extract_scores(markdown)

    if not markdown or not markdown.strip():
        return ValidationResult(False, ["Report is empty"], {})

    # 1. Citations must refer to collected sources.
    cited = {int(value) for value in _CITATION.findall(markdown)}
    source_count = len(summaries)
    bad = {index for index in cited if index < 1 or index > source_count}
    if bad:
        problems.append(f"Citations out of range: {sorted(bad)} (only {source_count} sources)")

    # 2. The three component scores and the overall score should be present.
    if require_scores:
        missing = [
            label
            for label, key in (
                ("Verdict Score", "verdict"),
                ("Product Credibility", "product_credibility"),
                ("Evidence Strength", "evidence_strength"),
                ("Purchasing Confidence", "purchasing_confidence"),
            )
            if scores.get(key) is None
        ]
        if missing:
            problems.append(f"Missing scores: {', '.join(missing)}")

    # 3. Overall verdict should not wildly outrun evidence strength.
    verdict = scores.get("verdict")
    evidence = scores.get("evidence_strength")
    if verdict is not None and evidence is not None and verdict > evidence + 45:
        problems.append(
            f"Verdict ({verdict}) is far above Evidence Strength ({evidence}); "
            "the conclusion is stronger than the evidence."
        )

    # 4. Limitations should be disclosed when evidence is thin.
    lowered = markdown.casefold()
    has_limitation_language = any(
        phrase in lowered
        for phrase in (
            "limited evidence",
            "insufficient evidence",
            "not enough evidence",
            "insufficient reliable",
            "evidence is thin",
            "limited information",
            "limited independent",
            "limited testing",
            "no independent",
            "unverified",
            "could not verify",
        )
    )
    if (evidence is not None and evidence < 55) and not has_limitation_language:
        problems.append("Evidence is weak but the report does not disclose the limitation.")

    # 5. Delivered report should not claim certainty with no customer evidence.
    if "no customer" not in lowered and "customer" in lowered:
        if re.search(r"customers (love|hate|overwhelmingly)", lowered) and not cited:
            problems.append("Customer sentiment claimed without cited evidence.")

    return ValidationResult(not problems, problems, scores)
def summarize_source_classes(summaries: list[SourceSummary], product_url: str = "") -> dict[str, int]:
    """Count sources per class, for the evidence-section breakdown."""

    counts: dict[str, int] = {name: 0 for name in SOURCE_CLASSES}
    for summary in summaries:
        kind = classify_source(summary, product_url=product_url)
        counts[kind] = counts.get(kind, 0) + 1
    return counts


def evidence_coverage(
    summaries: list[SourceSummary], product_url: str = ""
) -> dict[str, object]:
    """Return deterministic evidence-coverage metrics for scoring and diagnostics.

    Independent evidence is counted per distinct domain so that duplicate
    domains or syndicated copies of one page never inflate the count. The
    original product page and retailer/manufacturer pages are never counted as
    independent evidence.
    """

    counts = summarize_source_classes(summaries, product_url=product_url)

    independent_domains: set[str] = set()
    professional_domains: set[str] = set()
    customer_domains: set[str] = set()
    for summary in summaries:
        host = _host(summary.url).removeprefix("www.")
        if not host:
            continue
        if summary.error or summary.identity_match in ("uncertain", "primary"):
            continue
        if product_url and _same_host(host, product_url):
            # A separate, fetched customer-review page on a retailer may be
            # evidence. The actual listing itself is never independent.
            if not summary.source_kind or classify_source(summary, product_url=product_url) not in CUSTOMER_KINDS:
                continue
        cls = classify_source(summary, product_url=product_url)
        if cls in INDEPENDENT_CLASSES or cls == CUSTOMER:
            independent_domains.add(source_domain(summary.url))
        if cls in (
            "Independent laboratory testing",
            "Independent expert reviews",
            "Established technology publications",
        ):
            professional_domains.add(source_domain(summary.url))
        if cls in CUSTOMER_KINDS:
            customer_domains.add(source_domain(summary.url))

    domains = {
        _host(summary.url)
        for summary in summaries
        if _host(summary.url)
        and not (product_url and _same_host(_host(summary.url), product_url))
    }
    return {
        "counts": counts,
        "categories": [name for name, count in counts.items() if count],
        "independent_count": len(independent_domains),
        "professional_count": len(professional_domains),
        "customer_count": len(customer_domains),
        "unique_domains": len(independent_domains),
        "total_domains": len(domains),
        "total_sources": len(summaries),
    }


def missing_report_sections(markdown: str) -> list[str]:
    """Check the current format and retain support for saved legacy reports."""

    if markdown.lstrip().startswith("# Verdict Snapshot"):
        return [section for section in (
            "Product Overview", "What We Discovered", "Positive Signals",
            "Warning Signs", "Evidence Check", "Final Recommendation", "Sources",
        ) if not re.search(rf"^## {re.escape(section)}\s*$", markdown, re.I | re.M)]

    lowered = markdown.casefold()
    return [section for section in REQUIRED_REPORT_SECTIONS if section.casefold() not in lowered]


def strip_invalid_citations(markdown: str, source_count: int) -> tuple[str, int]:
    """Remove citation markers that do not map to a collected source."""

    removed = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal removed
        number = int(match.group(1))
        if 1 <= number <= source_count:
            return match.group(0)
        removed += 1
        return ""

    cleaned = _CITATION.sub(replace, markdown)
    return cleaned, removed
