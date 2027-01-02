"""Oxylabs Web Scraper API client for page scraping and search-engine scraping."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import requests

from .config import OXYLABS_SCRAPE_ENDPOINT, OXYLABS_SEARCH_ENDPOINT
from .errors import OxylabsError
from .models import SearchResult
from .search import ENGINES, SearchAttempt, build_search_url, parse_search_results

logger = logging.getLogger(__name__)


@dataclass
class ScrapeResult:
    url: str
    status_code: int
    html: str
    raw: dict[str, Any]


def _error_detail(data: Any) -> str:
    if isinstance(data, dict):
        for key in ("message", "error", "detail"):
            value = data.get(key)
            if value:
                return str(value)[:600]
        return str(data)[:600]
    return str(data)[:600]


def _first_result(data: Any) -> dict[str, Any] | None:
    if isinstance(data, dict):
        results = data.get("results")
        if isinstance(results, list) and results:
            first = results[0]
            return first if isinstance(first, dict) else None
        if isinstance(data.get("content"), str) or isinstance(data.get("html"), str):
            return data
    return None


def _result_html(result: dict[str, Any]) -> str:
    for key in ("content", "html", "body"):
        value = result.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _result_status(result: dict[str, Any], fallback: int) -> int:
    direct = result.get("status_code")
    if direct:
        try:
            return int(direct)
        except (TypeError, ValueError):
            pass

    metadata = result.get("metadata")
    if isinstance(metadata, dict):
        code = metadata.get("status_code")
        if code:
            try:
                return int(code)
            except (TypeError, ValueError):
                pass

        statuses = metadata.get("statuses")
        if isinstance(statuses, dict):
            for value in statuses.values():
                if isinstance(value, dict) and value.get("code"):
                    try:
                        return int(value["code"])
                    except (TypeError, ValueError):
                        continue

    return fallback


def _result_url(result: dict[str, Any], fallback: str) -> str:
    direct = result.get("url")
    if isinstance(direct, str) and direct.strip():
        return direct

    metadata = result.get("metadata")
    if isinstance(metadata, dict):
        url = metadata.get("url")
        if isinstance(url, str) and url.strip():
            return url

    return fallback


class OxylabsClient:
    """Thin, retrying wrapper around the Oxylabs Web Scraper API."""

    def __init__(
        self,
        api_key: str,
        *,
        endpoint: str = OXYLABS_SCRAPE_ENDPOINT,
        search_endpoint: str = OXYLABS_SEARCH_ENDPOINT,
        timeout: int = 300,
        retries: int = 2,
    ) -> None:
        if not api_key:
            raise OxylabsError(
                "OXYLABS_API_KEY is not set. Add it to .env or pass --oxylabs-key."
            )
        self.endpoint = endpoint
        self.search_endpoint = search_endpoint
        self.timeout = timeout
        self.retries = max(0, retries)
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            }
        )

    def scrape_detailed(
        self, url: str, *, run_js: bool = False, timeout: int | None = None
    ) -> tuple[ScrapeResult, dict[str, object]]:
        """Fetch a URL and return the result plus redacted attempt diagnostics."""

        payload = {"url": url, "output": ["html"], "run_js": bool(run_js)}
        request_timeout = max(5, min(int(timeout or self.timeout), self.timeout))
        started = time.monotonic()
        last_error: OxylabsError | None = None
        retries_used = 0

        for attempt in range(self.retries + 1):
            try:
                response = self.session.post(
                    self.endpoint, json=payload, timeout=request_timeout
                )
            except requests.RequestException as exc:
                last_error = OxylabsError(f"Oxylabs request failed: {exc}")
                if attempt < self.retries:
                    retries_used += 1
                    time.sleep(2**attempt)
                    continue
                raise last_error from exc

            if response.status_code in (401, 403):
                raise OxylabsError(
                    f"Oxylabs HTTP {response.status_code}: check OXYLABS_API_KEY"
                )

            if response.status_code in (429, 500, 502, 503, 504) and attempt < self.retries:
                logger.warning(
                    "Oxylabs returned HTTP %s while scraping; retrying (%s/%s)",
                    response.status_code,
                    attempt + 1,
                    self.retries,
                )
                retries_used += 1
                retry_after = response.headers.get("Retry-After")
                try:
                    delay = min(10, max(1, int(retry_after or 0))) if retry_after else min(10, 2 ** (attempt + 1))
                except ValueError:
                    delay = min(10, 2 ** (attempt + 1))
                time.sleep(delay)
                continue

            try:
                data = response.json()
            except ValueError as exc:
                raise OxylabsError(
                    f"Oxylabs returned non-JSON (HTTP {response.status_code}): "
                    f"{response.text[:300]}"
                ) from exc

            if not response.ok:
                raise OxylabsError(
                    f"Oxylabs HTTP {response.status_code}: {_error_detail(data)}"
                )

            result = _first_result(data)
            if result is None:
                raise OxylabsError(f"Oxylabs returned no results: {_error_detail(data)}")

            html = _result_html(result)
            status_code = _result_status(result, response.status_code)

            if status_code >= 400 or not html.strip():
                raise OxylabsError(
                    f"Oxylabs could not fetch {url} (target status {status_code})"
                )

            return ScrapeResult(
                url=_result_url(result, url),
                status_code=status_code,
                html=html,
                raw=data,
            ), {
                "status": "ok",
                "target_status": status_code,
                "retries": retries_used,
                "duration_seconds": round(time.monotonic() - started, 2),
                "error": "",
            }

        raise last_error or OxylabsError("Oxylabs request failed for an unknown reason")

    def scrape(self, url: str, *, run_js: bool = False, timeout: int | None = None) -> ScrapeResult:
        """Fetch a URL through Oxylabs and return its HTML."""

        result, _ = self.scrape_detailed(url, run_js=run_js, timeout=timeout)
        return result

    def search_detailed(
        self,
        query: str,
        *,
        engine: str = "duckduckgo",
        limit: int = 10,
        fallback: bool = True,
        fallback_limit: int = 2,
        timeout: int | None = None,
    ) -> tuple[list[SearchResult], list[dict[str, object]]]:
        """Use the search API first, with scraped search engines as fallbacks."""

        if engine not in ENGINES:
            raise OxylabsError(
                f"Unknown search engine '{engine}'. Choose from: {', '.join(ENGINES)}"
            )

        attempts: list[dict[str, object]] = []
        started = time.monotonic()
        try:
            response = self.session.post(
                self.search_endpoint,
                json={"query": query, "max_results": max(1, min(limit, 20))},
                timeout=min(int(timeout or 35), self.timeout),
            )
            if not response.ok:
                raise OxylabsError(f"Search API HTTP {response.status_code}")
            data = response.json()
            rows = data.get("results", []) if isinstance(data, dict) else []
            results = []
            seen_urls = set()
            for row in rows if isinstance(rows, list) else []:
                if not isinstance(row, dict):
                    continue
                url = row.get("url")
                if not isinstance(url, str) or urlparse(url).scheme not in ("http", "https") or not urlparse(url).netloc or url in seen_urls:
                    continue
                seen_urls.add(url)
                title = row.get("title")
                outline = row.get("outline")
                snippet = " ".join(part for part in outline if isinstance(part, str)) if isinstance(outline, list) else (outline if isinstance(outline, str) else "")
                results.append(SearchResult(title=title if isinstance(title, str) and title else url,
                                            url=url, snippet=snippet, engine="oxylabs_search", query=query))
                if len(results) >= max(1, min(limit, 20)):
                    break
            if not results:
                raise OxylabsError("Search API returned no usable results")
            attempts.append({"engine": "oxylabs_search", "status": "ok", "result_count": len(results),
                             "error": "", "duration_seconds": round(time.monotonic() - started, 2), "fallback": False})
            return results, attempts
        except (requests.RequestException, ValueError, OxylabsError) as exc:
            attempts.append({"engine": "oxylabs_search", "status": "error", "result_count": 0,
                             "error": str(exc)[:300], "duration_seconds": round(time.monotonic() - started, 2), "fallback": False})

        order = [engine]
        if fallback:
            fallbacks = [
                candidate for candidate in ENGINES if candidate != engine
            ][: max(0, fallback_limit)]
            order.extend(fallbacks)
        search_timeout = min(int(timeout or 35), self.timeout)

        for name in order:
            search_url = build_search_url(name, query, limit)
            started = time.monotonic()
            try:
                page = self.scrape(
                    search_url,
                    run_js=(name == "google"),
                    timeout=search_timeout,
                )
            except OxylabsError as exc:
                attempts.append(
                    {
                        "engine": name,
                        "status": "timeout" if "timed out" in str(exc).lower() else "error",
                        "result_count": 0,
                        "error": str(exc)[:300],
                        "duration_seconds": round(time.monotonic() - started, 2),
                        "fallback": name != engine,
                    }
                )
                continue

            results = parse_search_results(page.html, name, limit)
            if results:
                if name != engine:
                    logger.info("Fell back to %s for query %r", name, query)
                attempts.append(
                    {
                        "engine": name,
                        "status": "ok",
                        "result_count": len(results),
                        "error": "",
                        "duration_seconds": round(time.monotonic() - started, 2),
                        "fallback": name != engine,
                    }
                )
                return results, attempts
            attempts.append(
                {
                    "engine": name,
                    "status": "empty",
                    "result_count": 0,
                    "error": "no organic results parsed",
                    "duration_seconds": round(time.monotonic() - started, 2),
                    "fallback": name != engine,
                }
            )

        summary = "; ".join(f"{item['engine']}: {item['error']}" for item in attempts)
        raise OxylabsError(f"Search failed on every engine: {summary}")

    def search(
        self,
        query: str,
        *,
        engine: str = "duckduckgo",
        limit: int = 10,
        fallback: bool = True,
    ) -> list[SearchResult]:
        """Scrape a search-engine results page and parse organic results.

        Oxylabs fetches the SERP; the parser extracts titles, URLs, and snippets.
        If the requested engine yields nothing, up to two fallback engines are tried
        with bounded timeouts so a single failure never stalls the investigation.
        """

        results, _ = self.search_detailed(
            query, engine=engine, limit=limit, fallback=fallback
        )
        return results
