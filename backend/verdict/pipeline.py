"""UI-agnostic research pipeline.

The CLI in ``app.py`` prints progress with ``rich``. The website needs the same
steps but reports progress through a callback instead, so the flows live here
without any terminal code.

Three research modes are supported (Light / Medium / Deep), each with its own
search-query budget, scrape target, and time budget. Independent searches and
scrapes run concurrently where safe so a commercial investigation finishes
inside its target window (Light < 5 min, Medium < 10 min, Deep < 15 min).
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Callable, Iterable

from .config import Settings
from .diagnostics import InvestigationDiagnostics
from .errors import ExtractionError, LLMError, OxylabsError, VerdictError
from .evidence import verify_product_identity
from .extract import extract_page, extract_urls, normalize_url
from .models import ResearchPlan, SearchResult, Source, SourceSummary
from .llm import ai_available, build_llm
from .oxylabs_client import OxylabsClient
from .product import _product_key, build_research_queries, fallback_research_plan, identified_product, same_page
from .report import build_raw_report, report_footer
from .search import ENGINES, dedupe_key
from .summarizer import Summarizer
from .source_accounting import SourceLedger, domain, product_match, source_type

Progress = Callable[[str], None]

logger = logging.getLogger("verdict.pipeline")


def _noop(_message: str) -> None:
    return None


def short(value: str, limit: int = 62) -> str:
    value = " ".join(str(value).split())
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


# Research mode configuration: number of targeted search queries, search results
# per query, scrape targets, and time budget (seconds). Per the spec, the query
# count is the number of *targeted searches*, not a cap on accepted sources.
RESEARCH_MODES: dict[str, dict] = {
    "light": {
        "target_seconds": 300,  # under 5 minutes
        "queries": 4,
        "results_per_query": 7,
        "scrape_count": 5,
        "run_js": False,
        "label": "Light",
    },
    "medium": {
        "target_seconds": 600,  # under 10 minutes
        "queries": 5,
        "results_per_query": 9,
        "scrape_count": 7,
        "run_js": False,
        "label": "Medium",
    },
    "deep": {
        "target_seconds": 900,  # under 15 minutes
        "queries": 6,
        "results_per_query": 11,
        "scrape_count": 9,
        "run_js": False,
        "label": "Deep",
    },
}


@dataclass
class ResearchRequest:
    text: str = ""
    keywords: str = ""
    focus: str = ""
    engine: str = "yahoo"
    render: bool = False
    no_ai: bool = False
    limit: int | None = None
    scrape_count: int | None = None
    mode: str = "light"  # light | medium | deep


@dataclass
class ResearchResult:
    title: str
    markdown: str
    sources: list[dict] = field(default_factory=list)
    models: list[str] = field(default_factory=list)
    mode: str = "light"
    stage_timings: dict[str, float] = field(default_factory=dict)
    search_queries: int = 0
    sources_found: int = 0
    sources_accepted: int = 0
    sources_rejected: int = 0
    retry_count: int = 0
    api_failures: int = 0
    diagnostics: dict[str, object] = field(default_factory=dict)
    assessment: dict[str, object] | None = None


@dataclass
class StageTimings:
    """Wall-clock timings for each research stage (seconds)."""

    import_time: float = 0.0
    plan_time: float = 0.0
    search_time: float = 0.0
    scrape_time: float = 0.0
    summarize_time: float = 0.0
    report_time: float = 0.0
    total_time: float = 0.0

    def as_dict(self) -> dict[str, float]:
        return {
            "import_time": round(self.import_time, 2),
            "plan_time": round(self.plan_time, 2),
            "search_time": round(self.search_time, 2),
            "scrape_time": round(self.scrape_time, 2),
            "summarize_time": round(self.summarize_time, 2),
            "report_time": round(self.report_time, 2),
            "total_time": round(self.total_time, 2),
        }


def validate_request(req: ResearchRequest) -> ResearchRequest:
    """Clamp and sanity-check user input. Raises VerdictError on bad input."""

    req.text = " ".join(str(req.text or "").split())
    if not req.text:
        raise VerdictError("Paste a product URL.")
    if len(req.text) > 2000:
        raise VerdictError("Input is too long.")

    req.keywords = " ".join(str(req.keywords or "").split())[:300]
    req.focus = " ".join(str(req.focus or "").split())[:300]

    req.engine = (req.engine or "yahoo").strip().lower()
    if req.engine not in ENGINES:
        raise VerdictError(f"Unknown search engine '{req.engine}'.")

    req.mode = (req.mode or "light").strip().lower()
    if req.mode not in RESEARCH_MODES:
        raise VerdictError(f"Unknown research mode '{req.mode}'.")

    mode_cfg = RESEARCH_MODES[req.mode]

    if req.limit is not None:
        req.limit = max(1, min(int(req.limit), 50))
    else:
        req.limit = mode_cfg["queries"] * mode_cfg["results_per_query"]
    if req.scrape_count is not None:
        req.scrape_count = max(1, min(int(req.scrape_count), 20))
    else:
        req.scrape_count = mode_cfg["scrape_count"]
    return req


def _oxylabs(settings: Settings) -> OxylabsClient:
    if not settings.oxylabs_api_key:
        raise VerdictError("OXYLABS_API_KEY is not configured on the server.")
    return OxylabsClient(
        settings.oxylabs_api_key,
        endpoint=settings.oxylabs_endpoint,
        search_endpoint=settings.oxylabs_search_endpoint,
        timeout=settings.timeout,
    )


def _summarizer(settings: Settings) -> Summarizer:
    return Summarizer(build_llm(settings), settings)


def _ai_enabled(req: ResearchRequest, settings: Settings) -> bool:
    return not req.no_ai and ai_available(settings)


# A short-lived cache of scraped pages. Investigating the same product twice,
# or hitting the same URL from two search branches, should not scrape twice.
_SOURCE_CACHE: dict[tuple[str, bool], tuple[float, Source]] = {}
_SOURCE_CACHE_LOCK = threading.Lock()
_SOURCE_CACHE_TTL = float(os.getenv("VERDICT_SOURCE_CACHE_TTL", "1800") or 1800)
_SOURCE_CACHE_MAX = 250


def _cache_get(key: tuple[str, bool]) -> Source | None:
    if _SOURCE_CACHE_TTL <= 0:
        return None
    with _SOURCE_CACHE_LOCK:
        hit = _SOURCE_CACHE.get(key)
        if hit is None:
            return None
        stored_at, source = hit
        if time.time() - stored_at > _SOURCE_CACHE_TTL:
            _SOURCE_CACHE.pop(key, None)
            return None
        return source


def _cache_put(key: tuple[str, bool], source: Source) -> None:
    if _SOURCE_CACHE_TTL <= 0:
        return
    with _SOURCE_CACHE_LOCK:
        if len(_SOURCE_CACHE) >= _SOURCE_CACHE_MAX:
            # Drop the oldest quarter rather than evicting one at a time.
            for stale in sorted(_SOURCE_CACHE, key=lambda k: _SOURCE_CACHE[k][0])[
                : max(1, _SOURCE_CACHE_MAX // 4)
            ]:
                _SOURCE_CACHE.pop(stale, None)
        _SOURCE_CACHE[key] = (time.time(), source)


def clear_source_cache() -> None:
    with _SOURCE_CACHE_LOCK:
        _SOURCE_CACHE.clear()


def fetch_source(client: OxylabsClient, url: str, *, run_js: bool = False) -> Source:
    key = (url, bool(run_js))
    cached = _cache_get(key)
    if cached is not None:
        return cached

    page = client.scrape(url, run_js=run_js)
    source = extract_page(page.html, page.url or url, status_code=page.status_code)
    if not source.text.strip() or source.extraction_kind != "page":
        raise ExtractionError(f"No readable text found at {url}")
    _cache_put(key, source)
    return source


def gather_search_sources(
    client: OxylabsClient,
    results: list[SearchResult],
    progress: Progress,
    *,
    count: int,
    run_js: bool = False,
    diag: InvestigationDiagnostics | None = None,
    ledger: SourceLedger | None = None,
) -> tuple[list[Source], list[str]]:
    """Scrape selected search results concurrently (bounded by ``count``)."""

    # Build a candidate queue large enough to backfill failed scrapes.
    candidate_pool = list(results)
    sources: list[Source] = []
    partials: list[Source] = []
    collected: set[str] = set()
    failures: list[str] = []
    failure_lock = threading.Lock()
    if not candidate_pool:
        return sources, failures

    tried: set[str] = set()
    progress(f"Reading up to {count} sources (backfill enabled)")

    def scrape_one(result: SearchResult) -> tuple[Source | None, str | None]:
        record = ledger.get(result.url) if ledger else None
        try:
            source = fetch_source(client, result.url, run_js=run_js)
            if ledger and record:
                ledger.retrieved(record, source)
            return source, None
        except (OxylabsError, ExtractionError) as exc:
            if record:
                ledger.retrieval_failed(record, exc, extraction=isinstance(exc, ExtractionError))
            message = short(str(exc), 160)
            failure = f"{result.url}: {message}"
            with failure_lock:
                failures.append(failure)
                if diag is not None:
                    diag.failed_extractions += 1
                    diag.warnings.append(
                        f"Extraction failed: {short(result.url, 120)} ({message})"
                    )
            if result.snippet:
                return result.as_source(error=message), failure
            return None, failure

    # Consume candidates in small batches, backfilling until we reach the
    # required number of successful sources or exhaust the pool.
    index = 0
    batch_size = min(4, max(1, count))
    while len(sources) < count and index < len(candidate_pool):
        batch = [
            r for r in candidate_pool[index : index + batch_size * 2]
            if r.url not in tried
        ]
        index += batch_size * 2
        if not batch:
            continue
        for r in batch:
            tried.add(r.url)
        workers = min(4, len(batch))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="verdict-scrape") as pool:
            futures = {pool.submit(scrape_one, result): result for result in batch}
            # Preserve the ranked order even when lower-ranked pages respond first.
            for future, result in futures.items():
                try:
                    source, _failure = future.result()
                except Exception:  # noqa: BLE001 - individual branch failure is tolerated
                    source = None
                if source is None:
                    continue
                key = dedupe_key(source.url)
                if not key or key in collected:
                    continue
                collected.add(key)
                if source.error:
                    partials.append(source)
                    continue
                sources.append(source)
                if diag is not None:
                    diag.successful_extractions += 1
                progress(f"Read source {len(sources)}/{count}: {short(result.title)}")
                if len(sources) >= count:
                    break
        if len(sources) >= count:
            break

    return (sources + partials)[:count], failures


def select_evidence_sources(
    results: list[SearchResult],
    *,
    product_name: str,
    product_url: str,
    target_count: int,
    pool_size: int | None = None,
    brand: str = "",
) -> tuple[list[SearchResult], dict[str, int]]:
    """Deduplicate, identity-check, and rank results to prioritize independent evidence."""

    seen_keys: set[str] = set()
    deduped: list[SearchResult] = []
    duplicates = 0
    for result in results:
        if same_page(result.url, product_url):
            continue
        key = dedupe_key(result.url)
        if not key or key in seen_keys:
            duplicates += 1
            continue
        seen_keys.add(key)
        deduped.append(result)

    product_asin = _product_key(product_url)
    model_tokens = " ".join(
        re.findall(r"\b[A-Z]{0,3}\d{2,}[A-Z0-9]*\b", f"{product_name} {product_url}")
    )
    downranked_identity = 0
    scored: list[tuple[float, SearchResult, str]] = []
    fallback_scored: list[tuple[float, SearchResult, str]] = []
    for result in deduped:
        check = verify_product_identity(
            product_name,
            source_title=result.title,
            source_summary=result.snippet,
            product_model=model_tokens,
            product_asin=product_asin,
        )
        cls = source_type(result.url, result.title, result.snippet, brand)
        priority = {"expert": 6, "customer": 5, "community": 5, "news": 3,
                    "manufacturer": 2, "retailer": 1}.get(cls, 0)
        match = product_match(result.title, result.snippet, product_name)
        if match == "mismatch":
            continue
        score = priority * 10 + min(check.score, 1.0) * 4 + (1 if result.snippet else 0)
        if not check.accepted:
            downranked_identity += 1
            fallback_scored.append((score - 30, result, cls))
        else:
            scored.append((score, result, cls))

    scored.sort(key=lambda item: item[0], reverse=True)
    fallback_scored.sort(key=lambda item: item[0], reverse=True)
    if not scored:
        scored = fallback_scored
    if pool_size is None:
        pool_size = target_count
    pool_size = max(target_count, pool_size)

    selected: list[SearchResult] = []
    domain_counts: dict[str, int] = {}
    class_counts: dict[str, int] = {}
    # Reserve a place in the initial scrape set for a customer discussion or
    # review when one is available. Classification here is only a search hint.
    customer = next((item for item in scored if item[2] in ("community", "customer")), None)
    ordered = list(scored)
    if customer and target_count > 1:
        ordered.remove(customer)
        ordered.insert(min(target_count - 1, len(ordered)), customer)
    for score, result, cls in ordered:
        if len(selected) >= pool_size:
            break
        host = domain(result.url)
        if domain_counts.get(host, 0) >= 2 and len(selected) < pool_size - 1:
            continue
        if class_counts.get(cls, 0) >= max(2, target_count // 2) and len(selected) < pool_size - 1:
            continue
        selected.append(result)
        domain_counts[host] = domain_counts.get(host, 0) + 1
        class_counts[cls] = class_counts.get(cls, 0) + 1

    return selected, {
        "duplicates_removed": duplicates,
        "identity_rejected": downranked_identity,
        "unique_results": len(deduped),
    }


def dedupe_queries(queries: Iterable[str]) -> list[str]:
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


def run_parallel_searches(
    client: OxylabsClient,
    queries: list[str],
    progress: Progress,
    *,
    engine: str,
    results_per_query: int,
    primary_urls: set[str],
    deadline: float | None = None,
    max_workers: int = 5,
    diag: InvestigationDiagnostics | None = None,
) -> list[SearchResult]:
    """Run targeted searches concurrently, recording provider-level diagnostics."""

    merged: list[SearchResult] = []
    seen: set[str] = set()
    attempt_lock = threading.Lock()
    progress(f"Running {len(queries)} targeted search queries")

    def search_one(query: str) -> list[SearchResult]:
        if deadline is not None and time.monotonic() > deadline:
            if diag is not None:
                with attempt_lock:
                    diag.warnings.append(f"Search skipped (time budget): {short(query, 80)}")
            return []
        try:
            if hasattr(client, "search_detailed"):
                results, attempts = client.search_detailed(
                    query, engine=engine, limit=max(3, results_per_query), fallback_limit=2
                )
            else:
                results = client.search(
                    query, engine=engine, limit=max(3, results_per_query)
                )
                attempts = [
                    {
                        "engine": engine,
                        "status": "ok" if results else "empty",
                        "result_count": len(results),
                        "error": "" if results else "no organic results parsed",
                        "duration_seconds": 0.0,
                        "fallback": False,
                    }
                ]
        except OxylabsError as exc:
            if diag is not None:
                with attempt_lock:
                    diag.errors.append(f"Search failed for {short(query, 80)}: {short(str(exc), 200)}")
            return []
        if diag is not None:
            with attempt_lock:
                diag.search_providers.extend(attempts)
        return results

    workers = min(max_workers, max(1, len(queries)))
    ordered: dict[int, list[SearchResult]] = {}
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="verdict-search") as pool:
        futures = {
            pool.submit(search_one, query): index
            for index, query in enumerate(queries)
        }
        for future in as_completed(futures):
            index = futures[future]
            try:
                ordered[index] = future.result() or []
            except Exception:  # noqa: BLE001 - tolerate a broken branch
                ordered[index] = []

    # Track which query each result came from for diagnostics.
    for index, query in enumerate(queries):
        for result in ordered.get(index, []):
            result.query = query

    # Interleave results across queries (round-robin) instead of draining
    # query 0 first, so every query contributes candidates to scraping.
    max_len = max((len(ordered.get(i, [])) for i in range(len(queries))), default=0)
    for pos in range(max_len):
        for index in range(len(queries)):
            results_for_query = ordered.get(index, [])
            if pos >= len(results_for_query):
                continue
            result = results_for_query[pos]
            if any(same_page(result.url, p) for p in primary_urls):
                continue
            key = dedupe_key(result.url)
            if not key or key in seen:
                if diag is not None:
                    diag.duplicates_removed += 1
                continue
            seen.add(key)
            merged.append(result)

    progress(f"Found {len(merged)} unique search results")
    return merged


# --------------------------------------------------------------------------- flows


def _fail(message: str, diag: InvestigationDiagnostics) -> None:
    error = VerdictError(message)
    setattr(error, "diagnostics", diag.as_dict())
    raise error


def _sync_ledger(diag: InvestigationDiagnostics, ledger: SourceLedger) -> dict:
    counts = ledger.counts()
    diag.source_accounting = counts
    diag.source_ledger = ledger.public()
    diag.evidence_counts = dict(counts["by_type"])
    diag.evidence_categories = [k for k, v in diag.evidence_counts.items() if v]
    diag.unique_relevant_sources = counts["independent_domains"]
    diag.successful_extractions = counts["retrieved"]
    return counts


def run_review(req: ResearchRequest, settings: Settings, progress: Progress) -> ResearchResult:
    started = time.monotonic()
    timings = StageTimings()
    mode_cfg = RESEARCH_MODES.get(req.mode, RESEARCH_MODES["light"])
    deadline = started + mode_cfg["target_seconds"]
    diag = InvestigationDiagnostics(mode=req.mode)
    logger.info(
        "research_started mode=%s target_seconds=%s timeout_budget=%s",
        req.mode,
        mode_cfg["target_seconds"],
        mode_cfg["target_seconds"],
    )

    def mark(stage: str, begun: float) -> None:
        setattr(timings, stage, time.monotonic() - begun)

    try:
        product_url = normalize_url(req.text)
        if not product_url:
            found = extract_urls(req.text)
            product_url = found[0] if found else ""
        if not product_url:
            _fail("Enter a valid http(s) product URL.", diag)

        progress(f"{mode_cfg['label']} investigation starting")
        client = _oxylabs(settings)

        progress(f"Identifying product from {short(product_url)}")
        _t = time.monotonic()
        product = fetch_source(client, product_url, run_js=req.render)
        mark("import_time", _t)

        use_ai = _ai_enabled(req, settings)
        summarizer: Summarizer | None = None
        diag.ai_status = "ok" if use_ai else "disabled"

        _t = time.monotonic()
        if req.keywords:
            plan = ResearchPlan(name="", queries=[])
        elif not use_ai:
            plan = fallback_research_plan(product)
        else:
            summarizer = _summarizer(settings)
            progress("Analyzing the product details")
            try:
                plan = summarizer.derive_research_plan(product)
            except LLMError as exc:
                diag.ai_status = f"plan_failed: {short(str(exc), 120)}"
                diag.warnings.append("AI product planning failed; using deterministic queries.")
                plan = fallback_research_plan(product)

        queries, query_categories = build_research_queries(
            product,
            plan,
            keywords=req.keywords,
            max_queries=max(12, mode_cfg["queries"] * 2),
            min_queries=max(7, mode_cfg["queries"] * 2),
        )
        search_queries = queries[: mode_cfg["queries"]]
        diag.generated_queries = list(search_queries)
        diag.query_categories = {
            category: [q for q in items if q in search_queries]
            for category, items in query_categories.items()
            if any(q in search_queries for q in items)
        }
        mark("plan_time", _t)

        identity = identified_product(product, plan)
        ledger = SourceLedger(identity, plan.brand or identity.split()[0], product.title)
        primary_record = ledger.discover(product_url, product.title, primary=True)
        ledger.retrieved(primary_record, product)
        topic = f"{identity} review"
        if plan.name or plan.brand or plan.model or plan.category:
            detail = ", ".join(p for p in (plan.name, plan.model, plan.brand, plan.category) if p)
            progress(f"Product identified: {short(detail, 120)}")

        primary_urls = {product.url, product_url}
        _t = time.monotonic()
        merged = run_parallel_searches(
            client,
            search_queries,
            progress,
            engine=req.engine,
            results_per_query=mode_cfg["results_per_query"],
            primary_urls=primary_urls,
            deadline=deadline,
            diag=diag,
        )
        mark("search_time", _t)
        logger.info(
            "search_completed results=%d elapsed=%.1f",
            len(merged),
            time.monotonic() - started,
        )
        diag.results_returned = len(merged)
        for result in merged:
            ledger.discover(result.url, result.title)
        _sync_ledger(diag, ledger)
        if not merged:
            _fail("The search returned no independent results for this product.", diag)

        scrape_target = req.scrape_count or mode_cfg["scrape_count"]
        targets, selection = select_evidence_sources(
            merged,
            product_name=identity,
            product_url=product_url,
            target_count=scrape_target,
            pool_size=scrape_target * 2,
            brand=plan.brand or identity.split()[0],
        )
        diag.duplicates_removed += selection["duplicates_removed"]
        if selection["identity_rejected"]:
            diag.warnings.append(
                f"Downranked {selection['identity_rejected']} results with weak product identity."
            )
        if not targets:
            _fail("No relevant independent results matched this product.", diag)

        _t = time.monotonic()
        # Prefer selected targets first, then backfill from remaining merged results.
        target_urls = {r.url for r in targets}
        # Only backfill from candidates that passed identity verification.
        model_tokens = " ".join(
            re.findall(r"\b[A-Z]{0,3}\d{2,}[A-Z0-9]*\b", f"{identity} {product_url}")
        )
        product_asin = _product_key(product_url)
        backfill_pool = []
        for r in merged:
            if r.url in target_urls:
                continue
            check = verify_product_identity(
                identity,
                source_title=r.title,
                source_summary=r.snippet,
                product_model=model_tokens,
                product_asin=product_asin,
            )
            if check.accepted:
                backfill_pool.append(r)
        sources, failures = gather_search_sources(
            client, [*targets, *backfill_pool], progress,
            count=scrape_target, run_js=req.render, diag=diag, ledger=ledger,
        )
        _sync_ledger(diag, ledger)
        mark("scrape_time", _t)
        logger.info(
            "scrape_completed sources=%d failures=%d elapsed=%.1f",
            len(sources),
            len(failures),
            time.monotonic() - started,
        )
        if not sources:
            _fail(
                "None of the independent search results could be scraped:\n"
                + "\n".join(f"- {f}" for f in failures),
                diag,
            )

        progress("Validating sources")
        counts = dict(
            search_queries=len(search_queries),
            sources_found=len(ledger.records),
            sources_accepted=0,
            sources_rejected=len(ledger.records),
            api_failures=len(failures),
        )

        if not use_ai:
            md = build_raw_report(
                topic, [product, *sources], results=targets,
                note="AI summary disabled or no AI key configured.",
            )
            md += "\n\n" + report_footer([])
            mark("report_time", _t)
            timings.total_time = time.monotonic() - started
            diag.duration_seconds = timings.total_time
            diag.stage_timings = timings.as_dict()
            return ResearchResult(
                topic, md, sources=ledger.public(), mode=req.mode, stage_timings=timings.as_dict(),
                diagnostics=diag.as_dict(), **counts,
            )

        if summarizer is None:
            summarizer = _summarizer(settings)

        summaries: list[SourceSummary] = []
        llm_failures = 0
        _t = time.monotonic()
        progress("Extracting evidence from the product page")
        try:
            summary = summarizer.summarize_product_source(product, primary=True)
            if summary.summary.strip():
                summaries.append(summary)
                primary_record.analyzed = True
        except LLMError as exc:
            primary_record.analysis_error = "Source analysis failed"
            llm_failures += 1
            diag.errors.append(f"Product page summary failed: {short(str(exc), 160)}")
        for index, source in enumerate(sources, 1):
            record = ledger.get(source.url)
            if source.error:
                continue
            progress(f"Summarizing source {index}/{len(sources)}: {short(source.title)}")
            try:
                summary = summarizer.summarize_product_source(source)
                if summary.summary.strip():
                    summaries.append(summary)
                    if record:
                        record.analyzed = True
            except LLMError as exc:
                if record:
                    record.analysis_error = "Source analysis failed"
                llm_failures += 1
                diag.errors.append(f"Source summary failed: {short(source.title, 80)} ({short(str(exc), 120)})")
                continue
        mark("summarize_time", _t)
        if not summaries:
            _fail("The AI could not summarize any of the sources.", diag)
        if llm_failures:
            diag.ai_status = f"partial ({llm_failures} summary failures)"

        ledger.deduplicate()
        progress("Verifying claims and generating the report")
        _t = time.monotonic()
        body = summarizer.build_product_report(
            identity, ", ".join(search_queries), summaries,
            product_url=product.url or product_url, focus=req.focus, ledger=ledger,
        )
        accounting = _sync_ledger(diag, ledger)
        diag.claim_evidence = summarizer.last_claims
        diag.assessment = summarizer.last_assessment
        counts["sources_accepted"] = accounting["usable"]
        counts["sources_rejected"] = accounting["discovered"] - accounting["usable"]
        counts["api_failures"] += llm_failures
        mark("report_time", _t)
        timings.total_time = time.monotonic() - started
        diag.duration_seconds = timings.total_time
        diag.stage_timings = timings.as_dict()
        logger.info("research_completed mode=%s total_seconds=%.1f usable=%d",
                    req.mode, timings.total_time, accounting["usable"])
        return ResearchResult(
            topic, body, ledger.public(), sorted({s.model for s in summaries if s.model}),
            mode=req.mode, stage_timings=timings.as_dict(),
            diagnostics=diag.as_dict(), assessment=summarizer.last_assessment, **counts,
        )
    except VerdictError as exc:
        if not getattr(exc, "diagnostics", None):
            diag.duration_seconds = time.monotonic() - started
            diag.stage_timings = timings.as_dict()
            setattr(exc, "diagnostics", diag.as_dict())
        raise


def run_research(
    req: ResearchRequest, settings: Settings, progress: Progress = _noop
) -> ResearchResult:
    return run_review(validate_request(req), settings, progress)
