"""Product-page helpers that work without an AI call."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, unquote, urlparse

from .models import ResearchPlan, Source

_MARKETPLACES = (
    "amazon.com",
    "amazon",
    "walmart.com",
    "walmart",
    "ebay",
    "etsy",
    "best buy",
    "target",
    "aliexpress",
    "temu",
    "shein",
)

_PRICE_RE = re.compile(
    r"(?:US\s*\$|USD\s*|\$|£|€)\s*\d[\d,]*(?:\.\d{1,2})?",
    re.IGNORECASE,
)
_MARKETPLACE_PREFIX_RE = re.compile(
    r"^\s*(?:" + "|".join(re.escape(name) for name in _MARKETPLACES) + r")\s*[:\-|]\s*",
    re.IGNORECASE,
)
_MARKETPLACE_SUFFIX_RE = re.compile(
    r"\s*[:\-|]\s*(?:" + "|".join(re.escape(name) for name in _MARKETPLACES) + r")\s*$",
    re.IGNORECASE,
)
_BOILERPLATE_RE = re.compile(
    r"\b(?:free (?:shipping|delivery)|in stock|add to cart|buy now|prime delivery)\b",
    re.IGNORECASE,
)
_QUERY_PARAM_KEYS = ("k", "q", "query", "keyword", "keywords", "search")
_QUERY_RE = re.compile(r"[^\w\s'&+./:-]", re.UNICODE)
_SLUG_ID_RE = re.compile(r"^(?:b0[a-z0-9]{8}|[a-z]?\d{5,}|ref=.*|\d+)$", re.IGNORECASE)


def clean_product_title(title: str) -> str:
    """Remove store names, prices, and listing boilerplate from a title."""

    text = " ".join(str(title or "").split())
    if not text:
        return ""

    text = _MARKETPLACE_PREFIX_RE.sub("", text)
    text = _MARKETPLACE_SUFFIX_RE.sub("", text)
    text = _PRICE_RE.sub(" ", text)
    text = _BOILERPLATE_RE.sub(" ", text)

    segments = re.split(r"\s+[:\|]\s+", text)
    while (
        len(segments) > 1
        and len(segments[-1]) <= 40
        and not re.search(r"\d", segments[-1])
    ):
        segments.pop()
    text = " : ".join(segments)

    return " ".join(text.split()).strip(" -:|•·—–")


def _query_from_url(url: str) -> str:
    parsed = urlparse(url)
    params = parse_qs(parsed.query)
    for key in _QUERY_PARAM_KEYS:
        for value in params.get(key, []):
            candidate = " ".join(unquote(value).split())
            if candidate:
                return candidate
    return ""


def _slug_from_url(url: str) -> str:
    parsed = urlparse(url)
    segments = [unquote(segment) for segment in parsed.path.split("/") if segment]
    if not segments:
        return ""

    for index, segment in enumerate(segments):
        marker = segment.casefold()
        if marker == "gp" and index + 1 < len(segments):
            if segments[index + 1].casefold() == "product":
                continue
        if marker in {"dp", "gp", "product", "products", "ip", "item"}:
            if marker in {"product", "products", "ip", "item"} and index + 1 < len(segments):
                segments = [*segments[:index], segments[index + 1]]
            else:
                segments = segments[:index]
            break

    for segment in reversed(segments):
        slug = re.sub(r"\.[a-z0-9]{2,5}$", "", segment, flags=re.IGNORECASE)
        if _SLUG_ID_RE.match(slug):
            continue
        words = [part for part in re.split(r"[-_+]+", slug) if part]
        if len(words) < 2:
            continue
        candidate = " ".join(words)
        if re.search(r"[A-Za-z]", candidate):
            return candidate
    return ""


def _is_store_name(value: str) -> bool:
    lowered = value.casefold().strip(" .:|•·—–")
    return any(
        lowered == name or lowered == name.removesuffix(".com")
        for name in _MARKETPLACES
    )


def _first_sentence(text: str) -> str:
    text = " ".join(str(text or "").split())
    if not text:
        return ""
    sentence = re.split(r"(?<=[.!?])\s+", text)[0]
    return sentence[:160]


def finalize_search_query(query: str) -> str:
    query = " ".join(str(query or "").split())
    query = _QUERY_RE.sub(" ", query)
    query = " ".join(query.split()).strip(" -:|•·—–,.;")
    if len(query) > 120:
        query = query[:120].rsplit(" ", 1)[0].rstrip(" -:|•·—–,.;")

    lowered = query.casefold()
    if query and not lowered.endswith((" review", " reviews", " review)")):
        query = f"{query} review"
    return query


_QUERY_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("independent_review", "{core} review"),
    ("professional_testing", "{core} test benchmark"),
    ("customer_complaints", "{core} problems complaints"),
    ("community_experience", "{core} site:reddit.com"),
    ("claims_verification", "{core} specifications verified"),
    ("reliability_safety", "{core} reliability safety warranty"),
    ("alternatives", "{core} alternatives comparison"),
    ("price_value", "{core} price value worth it"),
)


def _core_product_term(source: Source, plan: ResearchPlan | None = None) -> str:
    """Return a compact product identifier suitable for search queries."""

    candidates: list[tuple[int, str]] = []
    if plan is not None:
        for value in (identified_product(source, plan), " ".join(p for p in (plan.brand, plan.model) if p)):
            cleaned = clean_product_title(value)
            if len(cleaned) >= 4 and re.search(r"[A-Za-z]", cleaned):
                candidates.append((0, cleaned))
    title = clean_product_title(source.title)
    if len(title) >= 4 and re.search(r"[A-Za-z]", title) and not _is_store_name(title):
        candidates.append((1, title))
    slug = _slug_from_url(source.url)
    if slug:
        candidates.append((2, slug))

    if not candidates:
        return "product"
    _, best = min(
        candidates,
        key=lambda item: (
            item[0],
            max(0, len(item[1].split()) - 6) * 10 + len(item[1]),
        ),
    )
    words = best.split()
    if len(words) > 10:
        best = " ".join(words[:10])
    return finalize_search_query(best).removesuffix(" review").strip()


def identified_product(source: Source, plan: ResearchPlan) -> str:
    """Retain the model when the planning provider returns it separately."""
    name = plan.name or source.title or source.url
    if plan.model and not re.search(r"(?<!\w)" + re.escape(plan.model) + r"(?!\w)", name, re.I):
        name += " " + plan.model
    return name


def _dedupe_queries(queries: Iterable[str]) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for query in queries:
        query = " ".join(str(query or "").split()).strip(" \"'`*")
        if len(query) < 4:
            continue
        key = query.casefold()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(query)
    return cleaned


def build_research_queries(
    source: Source,
    plan: ResearchPlan | None = None,
    *,
    keywords: str = "",
    max_queries: int = 12,
    min_queries: int = 5,
) -> tuple[list[str], dict[str, list[str]]]:
    """Return category-balanced queries and a category -> queries map.

    Guarantees that even a short (Light) investigation covers independent
    reviews, community/customer feedback, and complaints/benchmarks instead of
    burning every query on a single retailer or manufacturer phrasing.
    """

    core = " ".join(keywords.split())[:120].strip() if keywords else _core_product_term(source, plan)
    core = re.sub(r"\s+reviews?$", "", core, flags=re.I).strip()
    if not core:
        core = "product"

    ai_queries = _dedupe_queries(plan.queries) if plan is not None else []
    generated: list[str] = []
    categorized: dict[str, list[str]] = {}

    def add(query: str, category: str) -> None:
        # Preserve the intent of complaint, owner and forum queries. Appending
        # "review" to every query biases results toward editorial listings.
        query = " ".join(_QUERY_RE.sub(" ", query).split())[:140].strip()
        if len(query) > 140:
            return
        key = query.casefold()
        if any(existing.casefold() == key for existing in generated):
            return
        generated.append(query)
        categorized.setdefault(category, []).append(query)

    ai_by_category: dict[str, list[str]] = {}
    for query in ai_queries:
        lowered = query.casefold()
        if any(marker in lowered for marker in ("reddit", "forum", "community")):
            category = "community_experience"
        elif any(marker in lowered for marker in ("complaint", "problem", "issue", "defect", "scam")):
            category = "customer_complaints"
        elif any(marker in lowered for marker in ("test", "benchmark", "lab", "measured")):
            category = "professional_testing"
        elif any(marker in lowered for marker in ("alternative", " vs ", "compare", "comparison")):
            category = "alternatives"
        elif any(marker in lowered for marker in ("price", "value", "worth", "cost")):
            category = "price_value"
        elif any(marker in lowered for marker in ("safety", "reliability", "recall", "warranty")):
            category = "reliability_safety"
        elif any(marker in lowered for marker in ("spec", "claim", "verify")):
            category = "claims_verification"
        else:
            category = "independent_review"
        ai_by_category.setdefault(category, []).append(query)

    # The first four searches cover distinct evidence needs in every mode.
    # Additional AI and claim-specific queries use the remaining budget.
    balanced = (
        ("independent_review", "{core} independent review"),
        ("professional_testing", "{core} hands on test measurements"),
        ("customer_complaints", "{core} owner problems complaints"),
        ("community_experience", "{core} owner experience site:reddit.com"),
        *_QUERY_CATEGORIES[4:],
    )
    for category, template in balanced:
        if len(generated) >= max_queries:
            break
        preferred = (ai_by_category.get(category) or [template.format(core=core)])[0]
        if keywords and category == "independent_review":
            preferred = finalize_search_query(core)
        # Search operators in AI output are optional; the built-in forum
        # query remains usable with every configured search provider.
        add(preferred, category)
    for category, candidates in ai_by_category.items():
        for query in candidates:
            if len(generated) < max_queries:
                add(query, category)

    for category, template in _QUERY_CATEGORIES:
        if len(generated) >= max_queries:
            break
        if categorized.get(category):
            continue
        add(template.format(core=core), category)

    for category, template in _QUERY_CATEGORIES:
        if len(generated) >= min_queries:
            break
        add(template.format(core=core), category)

    return generated[:max_queries], categorized


def fallback_research_plan(source: Source) -> ResearchPlan:
    """Build a category-balanced research plan without the AI."""

    name = clean_product_title(source.title)
    if not name or _is_store_name(name):
        name = ""

    queries, _ = build_research_queries(source, max_queries=8)
    return ResearchPlan(name=name, queries=queries)


def fallback_search_query(source: Source) -> str:
    """Build a reasonable review query from a product page without the AI."""

    query = _query_from_url(source.url)
    if query:
        return finalize_search_query(query)

    title = clean_product_title(source.title)
    if (
        len(title) >= 4
        and re.search(r"[A-Za-z]", title)
        and not _is_store_name(title)
    ):
        return finalize_search_query(title)

    query = _slug_from_url(source.url) or _first_sentence(source.description)
    return finalize_search_query(query) or "product review"


def _product_key(url: str) -> str:
    path = urlparse(url).path
    match = re.search(
        r"/(?:dp|gp/product|product|d|clp|aw/d)/([a-z0-9]{10})(?:[/?#]|$)",
        path,
        re.IGNORECASE,
    )
    if match:
        return match.group(1).upper()

    for segment in path.split("/"):
        if (
            re.fullmatch(r"[a-z0-9]{10}", segment, re.IGNORECASE)
            and re.search(r"\d", segment)
            and re.search(r"[a-z]", segment, re.IGNORECASE)
        ):
            return segment.upper()
    return ""


def same_page(left: str, right: str) -> bool:
    """Return True when two URLs point at the same page, ignoring tracking."""

    if not left or not right:
        return False

    # A retailer's review page can share an ASIN with its product listing.
    # Keep it available for customer research as a distinct page.
    def review_page(value: str) -> bool:
        return bool(re.search(r"/(?:product-reviews|customer-reviews|reviews)/",
                              urlparse(value).path, re.I))

    if review_page(left) != review_page(right):
        return False

    left_key = _product_key(left)
    if left_key and left_key == _product_key(right):
        return True

    def parts(value: str) -> tuple[str, str]:
        parsed = urlparse(value)
        host = (parsed.hostname or "").casefold()
        host = host[4:] if host.startswith("www.") else host
        path = parsed.path.rstrip("/") or "/"
        return host, path

    return parts(left) == parts(right)
