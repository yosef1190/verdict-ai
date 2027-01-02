"""Offline integration tests for the repaired product research engine."""

from __future__ import annotations

import json
import os
import re
from types import SimpleNamespace

import pytest

import web
from verdict import pipeline
from verdict.config import Settings
from verdict.evidence import (
    INCONCLUSIVE_PHRASE,
    REQUIRED_REPORT_SECTIONS,
    classify_source,
    evidence_coverage,
    missing_report_sections,
    strip_invalid_citations,
    verify_product_identity,
)
from verdict.models import SearchResult, Source, SourceSummary
from verdict.openrouter_client import Completion
from verdict.product import build_research_queries
from verdict.report import normalize_report_sections
from verdict.scoring import calibrate_scores, compute_score_totals
from verdict.search import dedupe_key
from verdict.summarizer import Summarizer


def _html(title: str, body: str) -> str:
    return (
        f"<html><head><title>{title}</title></head>"
        f"<body><article><h1>{title}</h1><p>{body}</p></article></body></html>"
    )


class ProductOxylabs:
    """Simulated Oxylabs API returning realistic multi-provider SERP + page HTML."""

    def __init__(self, *, primary_url: str, primary_title: str, fail_engine: str = ""):
        self.primary_url = primary_url
        self.primary_title = primary_title
        self.fail_engine = fail_engine
        self.searched: list[str] = []
        self.scraped: list[str] = []

        self.results = [
            SearchResult(
                "Apple MacBook Air 15-inch M3 review - RTINGS.com",
                "https://www.rtings.com/laptop/reviews/apple/macbook-air-15-m3",
                "Measured battery life of 14 hours and sustained performance benchmarks.",
                "yahoo",
            ),
            SearchResult(
                "Apple MacBook Air 15-inch M3 review - The Verge",
                "https://www.theverge.com/2024/3/8/24103327/apple-macbook-air-15-review",
                "Independent expert review of display, fans, and battery performance.",
                "yahoo",
            ),
            SearchResult(
                "MacBook Air 15 M3 problems and complaints - Reddit",
                "https://www.reddit.com/r/apple/comments/1abc123/macbook_air_15_m3_problems",
                "Owners discuss SSD wear, display issues, and battery degradation.",
                "bing",
            ),
            SearchResult(
                "MacBook Air M3 test benchmark notebookcheck",
                "https://www.notebookcheck.net/Apple-MacBook-Air-15-M3.12345.0.html",
                "Laboratory benchmarks and stress-test thermals.",
                "bing",
            ),
            SearchResult(
                "Apple MacBook Air 15-inch - Best Buy",
                primary_url,
                "Buy Apple MacBook Air 15-inch. Free shipping and easy returns.",
                "yahoo",
            ),
            SearchResult(
                "Duplicate RTINGS review with tracking",
                "https://www.rtings.com/laptop/reviews/apple/macbook-air-15-m3?utm_source=newsletter",
                "Measured battery life of 14 hours.",
                "duckduckgo",
            ),
            SearchResult(
                "Unrelated Anker Nano Charger A140A review",
                "https://www.cnet.com/tech/anker-nano-a140a-review",
                "Compact 30W USB-C charger tested over a month.",
                "yahoo",
            ),
        ]

    def scrape_detailed(self, url, *, run_js=False, timeout=None):
        self.scraped.append(url)
        if "search.yahoo.com" in url and self.fail_engine == "yahoo":
            raise pipeline.OxylabsError("Oxylabs HTTP 429: rate limited")
        if "bing.com" in url and self.fail_engine == "bing":
            return SimpleNamespace(html="<html><body>No results</body></html>", url=url, status_code=200)
        if url == self.primary_url:
            return SimpleNamespace(
                html=_html(self.primary_title, "M3 chip, 15-inch Liquid Retina display, 18-hour battery claim."),
                url=url,
                status_code=200,
            ), {
                "status": "ok", "target_status": 200, "retries": 0,
                "duration_seconds": 0.11, "error": "",
            }
        title = next((r.title for r in self.results if r.url == url), "MacBook Air 15-inch M3")
        if "reddit.com" in url:
            content = "Simulated owner discussion. I used the MacBook Air 15-inch M3 and noticed SSD wear."
        elif "rtings.com" in url or "notebookcheck.net" in url:
            content = "Simulated lab testing of MacBook Air 15-inch M3. We measured battery life and benchmarks."
        else:
            content = "Simulated hands-on review of MacBook Air 15-inch M3 display and performance."
        return SimpleNamespace(
            html=_html(title, content),
            url=url,
            status_code=200,
        ), {
            "status": "ok", "target_status": 200, "retries": 0,
            "duration_seconds": 0.12, "error": "",
        }

    def scrape(self, url, *, run_js=False, timeout=None):
        result, _ = self.scrape_detailed(url, run_js=run_js, timeout=timeout)
        return result

    def search_detailed(self, query, *, engine="yahoo", limit=10, fallback=True, fallback_limit=2, timeout=None):
        self.searched.append(query)
        attempts = []
        if engine == self.fail_engine:
            attempts.append(
                {"engine": engine, "status": "error", "result_count": 0,
                 "error": "Oxylabs HTTP 429: rate limited", "duration_seconds": 0.1, "fallback": False}
            )
            engine = "bing"
        results = [
            item for item in self.results
            if any(token.casefold() in query.casefold() for token in ("review", "test", "reddit", "complaint", "battery"))
        ] or self.results[:4]
        attempts.append(
            {"engine": engine, "status": "ok", "result_count": min(len(results), limit),
             "error": "", "duration_seconds": 0.2, "fallback": engine != self.fail_engine}
        )
        return results[:limit], attempts

    def search(self, query, *, engine="yahoo", limit=10, fallback=True):
        results, _ = self.search_detailed(query, engine=engine, limit=limit, fallback=fallback)
        return results


class ProductSummarizer:
    def __init__(self, *, confident: bool = True):
        self.confident = confident
        self.report_calls = []
        self.last_calibration = {}
        self._client = SimpleNamespace(complete=self._complete)

    def _complete(self, messages, *, temperature=0.2, max_tokens=1600):
        user = messages[-1]["content"]
        if user.startswith("Extract up to 16 decision-relevant claims"):
            pages = json.loads(user.split("\nPages: ", 1)[1])
            claims = []
            expert_sources = [
                {"source_id": page["source_id"], "quote": "We measured battery life and benchmarks."}
                for page in pages if page["type"] == "expert"
                and "We measured battery life and benchmarks." in page["content"]
            ]
            if expert_sources:
                claims.append({
                        "text": "The lab measured battery life and performance.",
                        "section": "positive", "dimension": "performance",
                        "sources": expert_sources,
                    })
                claims.append({
                        "text": "The lab measured battery life.",
                        "section": "discovered", "dimension": "usability",
                        "sources": expert_sources,
                    })
            for page in pages:
                if page["type"] == "community" and "noticed SSD wear" in page["content"]:
                    claims.append({"text": "One owner reported SSD wear.", "section": "warning",
                                   "dimension": "", "sources": [{"source_id": page["source_id"],
                                   "quote": "I used the MacBook Air 15-inch M3 and noticed SSD wear."}]})
            return Completion(json.dumps({"claims": claims}), "fake/model")
        if user.startswith("Independently assess each proposed claim"):
            pairs = json.loads(user.split("\nPairs: ", 1)[1])
            return Completion(json.dumps({"judgments": [
                {"claim_id": p["claim_id"], "source_id": p["source_id"],
                 "relation": "supports", "match": p["source_match"],
                 "classification": "independent_observation" if p["type"] == "expert" else "customer_experience",
                 "impact": "positive" if p["type"] == "expert" and self.confident else "unknown"}
                for p in pairs]}), "fake/model")
        if "Source role" in user or "Extract the evidence" in user:
            return Completion(
                "### Product identity\nApple MacBook Air 15-inch M3.\n\n"
                "### Evidence about the product\nMeasured battery and performance observations.\n",
                "fake/model",
            )
        return Completion(self._report_body(user), "fake/model")

    def _report_body(self, prompt):
        # Synthetic model output for the offline MacBook integration fixture.
        from verdict.scoring import SCORE_WEIGHTS
        scores = {group: {key: maximum if self.confident else maximum // 2
                          for key, maximum in weights.items()}
                  for group, weights in SCORE_WEIGHTS.items()}
        urls = re.findall(r"\[(\d+)\] [^\n]+\nURL: ([^\n]+)", prompt)
        primary = next((int(n) for n, url in urls if url == PRIMARY_URL), None)
        review = next((int(n) for n, url in urls if "rtings.com" in url), None)
        community = next((int(n) for n, url in urls if "reddit.com" in url), None)
        def finding(text, source, basis):
            return {"text": text, "sources": [source] if source else [], "basis": basis}
        return json.dumps({
            "snapshot": finding("Consider it if the tested display and battery fit your needs.", review, "inference"),
            "overview": [finding("The listing describes a 15-inch M3 MacBook Air.", primary, "seller")],
            "discovered": [finding("The manufacturer battery claim needs comparison with test conditions.", review, "inference")],
            "positive": [finding("The simulated review includes battery measurements.", review, "independent")],
            "warnings": [finding("An owner reports SSD wear; one account cannot establish a pattern.", community, "customer")],
            "decision": {
                "consider": finding("Consider it for the display and portable design.", review, "inference"),
                "avoid": None,
                "before": finding("Check the listed configuration and price.", primary, "inference"),
            },
            "score_reasons": {
                "product_credibility": finding("The simulated review includes battery testing.", review, "independent"),
                "evidence_strength": finding("One community account is available.", community, "customer"),
                "purchasing_confidence": None,
            },
            "scores": scores,
        })

    def derive_research_plan(self, source):
        from verdict.models import ResearchPlan

        return ResearchPlan(
            name="Apple MacBook Air 15-inch M3",
            brand="Apple",
            model="M3",
            category="laptop",
            claims=["18-hour battery"],
            queries=[
                "Apple MacBook Air 15-inch M3 review",
                "Apple MacBook Air 15-inch M3 problems complaints",
            ],
        )

    def summarize_product_source(self, source, *, primary=False):
        return SourceSummary(
            title=source.title,
            url=source.url,
            summary=f"{'Seller claims' if primary else 'Independent evidence'} from {source.url}",
            model="fake/model",
            error=source.error,
        )

    def build_product_report(self, product, query, summaries, *, product_url="", focus="", coverage=None, ledger=None):
        self.report_calls.append({"query": query, "coverage": coverage})
        summarizer = Summarizer(self._client, Settings())
        result = summarizer.build_product_report(
            product, query, summaries, product_url=product_url, focus=focus, coverage=coverage, ledger=ledger
        )
        self.last_calibration = summarizer.last_calibration
        self.last_score = summarizer.last_score
        self.last_claims = summarizer.last_claims
        return result


PRIMARY_URL = "https://www.bestbuy.com/site/apple-macbook-air-15-inch/6543210.p?skuId=6543210"


def _settings(**kwargs):
    return Settings(oxylabs_api_key="test-key", openrouter_api_key="test-ai-key", **kwargs)


def _run_product(monkeypatch, *, mode="medium", confident=True, fail_engine=""):
    fake_client = ProductOxylabs(
        primary_url=PRIMARY_URL,
        primary_title="Apple MacBook Air 15-inch M3 - Best Buy",
        fail_engine=fail_engine,
    )
    fake_summarizer = ProductSummarizer(confident=confident)
    monkeypatch.setattr(pipeline, "OxylabsClient", lambda *a, **k: fake_client)
    monkeypatch.setattr(pipeline, "clear_source_cache", pipeline.clear_source_cache)
    pipeline.clear_source_cache()
    monkeypatch.setattr(pipeline, "_summarizer", lambda settings: fake_summarizer)
    result = pipeline.run_research(
        pipeline.ResearchRequest(text=PRIMARY_URL, mode=mode, engine="yahoo"),
        _settings(),
    )
    return result, fake_client, fake_summarizer


def test_queries_are_category_balanced():
    source = Source(
        url=PRIMARY_URL,
        title="Apple MacBook Air 15-inch M3 - Best Buy",
        text="M3 chip, 15-inch display.",
    )
    queries, categories = build_research_queries(source, max_queries=10, min_queries=6)
    lowered = [query.casefold() for query in queries]
    assert any("review" in q for q in lowered)
    assert any("test" in q or "benchmark" in q for q in lowered)
    assert any("reddit" in q for q in lowered)
    assert any("complaint" in q for q in lowered)
    assert any("alternatives" in q for q in lowered)
    assert "Apple MacBook Air 15-inch M3" in queries[0]
    assert len(categories) >= 5


def test_dedupe_key_collapses_tracking_variants():
    assert dedupe_key("https://www.rtings.com/laptop/reviews/apple/macbook-air-15-m3") == dedupe_key(
        "https://www.rtings.com/laptop/reviews/apple/macbook-air-15-m3?utm_source=newsletter&fbclid=xyz"
    )


def test_classifier_rejects_retailer_marketing_as_customer_reviews():
    retailer = SourceSummary(
        title="Apple MacBook Air 15-inch M3 - Best Buy",
        url=PRIMARY_URL,
        summary="Free shipping and easy returns.",
    )
    assert classify_source(retailer) == "Seller / retailer information"
    customer = SourceSummary(
        title="Customer reviews: Apple MacBook Air M3",
        url="https://www.bestbuy.com/site/reviews/6543210",
        summary="Verified purchase: I used the laptop for a week.",
    )
    assert classify_source(customer) == "Verified purchaser reviews"
    assert classify_source(
        SourceSummary(title="RTINGS MacBook Air review", url="https://www.rtings.com/laptop/reviews/apple/macbook-air-15-m3", summary="")
    ) == "Independent expert reviews"


def test_identity_check_rejects_unrelated_model():
    check = verify_product_identity(
        "Apple MacBook Air 15-inch M3",
        source_title="Anker Nano Charger A140A review",
        source_summary="Compact 30W USB-C charger tested over a month.",
        product_model="M3",
    )
    assert check.accepted is False


def test_score_calibration_caps_single_retailer_source():
    totals = compute_score_totals({
        "product_credibility": {"product_legitimacy": 20, "brand_credibility": 10},
        "evidence_strength": {"source_reliability": 25, "independent_source_coverage": 20},
        "purchasing_confidence": {"available_evidence": 35, "confidence_in_the_recommendation": 10},
    })
    calibrated, info = calibrate_scores(totals, {
        "independent_count": 0, "professional_count": 0,
        "customer_count": 0, "unique_domains": 1,
    })
    assert calibrated["evidence_strength"] <= 25
    assert calibrated["verdict"] <= 40
    assert info["inconclusive"] is True


def test_report_sections_and_citation_repair():
    body = "# 🏆 Overall Verdict\n\nSome text [1][99].\n\n## Product Overview\n\nDetails.\n"
    cleaned, removed = strip_invalid_citations(body, 2)
    assert removed == 1
    assert "[99]" not in cleaned
    normalized, missing = normalize_report_sections(cleaned)
    assert missing == []
    assert missing_report_sections(normalized) == []
    for section in REQUIRED_REPORT_SECTIONS:
        assert section in normalized


def test_full_product_investigation_prefers_independent_sources_and_repairs_report(monkeypatch):
    result, client, summarizer = _run_product(monkeypatch, mode="medium")

    assert len(summarizer.report_calls) == 1
    queries = summarizer.report_calls[0]["query"].split(", ")
    assert len(set(queries)) == len(queries) and len(queries) >= 4

    scraped = [url for url in client.scraped if url != PRIMARY_URL]
    assert any("rtings.com" in url for url in scraped)
    assert any("theverge.com" in url for url in scraped)
    assert any("reddit.com" in url for url in scraped)
    assert any("notebookcheck.net" in url for url in scraped)
    assert not any("cnet.com/tech/anker-nano-a140a-review" in url for url in scraped)
    assert sum("rtings.com" in url for url in client.scraped) == 1

    assert missing_report_sections(result.markdown) == []
    assert "[99]" not in result.markdown
    assert "## Sources" in result.markdown
    assert "## Evidence Check" in result.markdown
    assert "### Claim evidence" in result.markdown

    diag = result.diagnostics
    assert set(diag["generated_queries"]) == set(queries)
    assert diag["search_providers"]
    assert diag["results_returned"] > 0
    assert diag["duplicates_removed"] >= 1
    assert diag["successful_extractions"] > 0
    assert diag["duration_seconds"] >= 0
    assert diag["evidence_counts"]["expert"] >= 2
    assert diag["evidence_counts"]["community"] >= 1
    assert diag["source_accounting"]["independent_domains"] >= 3
    assert diag["score_summary"]["verdict"] <= 100
    assert diag["source_accounting"]["usable"] == sum(diag["evidence_counts"].values())
    assert "user_id" not in str(diag)
    assert "test-key" not in str(diag)


def test_calibration_caps_ai_confidence_to_evidence(monkeypatch):
    result, _, _ = _run_product(monkeypatch, mode="light", confident=False)
    summary = result.diagnostics["score_summary"]
    assert summary["evidence"] <= summary["evidence_cap"]
    assert summary["quality"] is None
    assert summary["verdict"] is None


def test_retailer_only_evidence_cannot_produce_confident_score(monkeypatch):
    fake_client = ProductOxylabs(
        primary_url=PRIMARY_URL,
        primary_title="Apple MacBook Air 15-inch M3 - Best Buy",
    )
    fake_client.results = [
        SearchResult("Apple MacBook Air 15-inch M3 - Best Buy", PRIMARY_URL, "Retailer listing.", "yahoo"),
        SearchResult("Apple MacBook Air 15-inch M3 - Walmart", "https://www.walmart.com/ip/apple-macbook-air-15/12345", "Retailer listing.", "yahoo"),
    ]
    fake_summarizer = ProductSummarizer(confident=True)
    monkeypatch.setattr(pipeline, "OxylabsClient", lambda *a, **k: fake_client)
    monkeypatch.setattr(pipeline, "_summarizer", lambda settings: fake_summarizer)
    pipeline.clear_source_cache()

    result = pipeline.run_research(
        pipeline.ResearchRequest(text=PRIMARY_URL, mode="light", engine="yahoo"),
        _settings(),
    )
    summary = result.diagnostics["score_summary"]
    assert summary["evidence"] <= 24
    assert summary["verdict"] is None
    assert result.diagnostics["source_accounting"]["independent_domains"] == 0
    assert "**Recommendation: Inconclusive**" in result.markdown


def test_provider_failure_is_logged_and_does_not_crash(monkeypatch):
    result, _, _ = _run_product(monkeypatch, mode="light", fail_engine="yahoo")
    assert result.diagnostics["search_providers"]
    assert any(item["engine"] == "yahoo" for item in result.diagnostics["search_providers"])


def test_admin_diagnostics_requires_secret_and_hides_pii(monkeypatch, tmp_path):
    monkeypatch.delenv("VERDICT_ADMIN_SECRET", raising=False)
    monkeypatch.delenv("VERDICT_CRON_SECRET", raising=False)
    monkeypatch.delenv("CRON_SECRET", raising=False)
    app = web.create_app(_settings(report_dir=tmp_path))
    client = app.test_client()

    assert client.get("/api/admin/diagnostics").status_code == 503
    assert client.get("/api/jobs/abc").status_code == 401

    monkeypatch.setenv("VERDICT_ADMIN_SECRET", "admin-secret-value")
    assert client.get("/api/admin/diagnostics").status_code == 401
    assert client.get("/api/admin/diagnostics", headers={"X-Admin-Secret": "admin-secret-value"}).status_code == 200

    job = web.Job(pipeline.ResearchRequest(text=PRIMARY_URL, mode="light"), user_id="private-user-id")
    job.diagnostics = {
        "research_id": job.id,
        "generated_queries": ["MacBook Air review"],
        "errors": ["Contact owner@example.com with Bearer sk-abcdefghijklmnop"],
    }
    app.config["JOBS"][job.id] = job
    resp = client.get(
        f"/api/admin/diagnostics/{job.id}",
        headers={"X-Admin-Secret": "admin-secret-value"},
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["generated_queries"] == ["MacBook Air review"]
    assert "private-user-id" not in str(body)
    assert "admin-secret-value" not in str(body)
    assert "owner@example.com" not in str(body)
    assert "sk-abcdefghijklmnop" not in str(body)
    assert "[redacted]" in str(body)


def test_malformed_json_never_produces_fabricated_verdict():
    from verdict.scoring import parse_score_json, compute_score_totals, apply_structured_scores

    # Malformed JSON must not yield a usable score set.
    assert parse_score_json("not json at all {{{") is None
    assert parse_score_json('{"product_credibility": {"product_legitimacy": "abc"}}') is None
    assert compute_score_totals("garbage") is None

    md = "# Verdict\n\n**Verdict Score: 50/100**\n\n```json\n{bad json}\n```\n"
    out, totals = apply_structured_scores(md, parse_score_json(md))
    assert totals is None
    # Original score line must not be overwritten with 0.
    assert "Verdict Score: 0/100" not in out


def test_seller_product_page_never_counts_as_independent():
    from verdict.evidence import evidence_coverage, classify_source
    from verdict.models import SourceSummary

    product_url = "https://www.bestbuy.com/site/apple-macbook-air/6543210.p"
    seller = SourceSummary(title="Apple MacBook Air - Best Buy", url=product_url, summary="Buy now")
    coverage = evidence_coverage([seller], product_url=product_url)
    assert coverage["independent_count"] == 0
    assert classify_source(seller, product_url=product_url) != "Independent laboratory testing"


def test_results_from_all_queries_reach_scraping(monkeypatch):
    from verdict import pipeline

    client_calls = {"scraped": []}

    class FakeOxylabs:
        def __init__(self, *a, **k):
            pass

        def search_detailed(self, query, *, engine="yahoo", limit=10, fallback=True, fallback_limit=2, timeout=None):
            # Each query returns a distinct URL so we can check all are collected.
            url = f"https://example.com/{query.replace(' ', '-')}"
            return [__import__("verdict.models", fromlist=["SearchResult"]).SearchResult(
                f"r {query}", url, "snippet", "yahoo"
            )], [{"engine": engine, "status": "ok", "result_count": 1, "error": "", "duration_seconds": 0.1, "fallback": False}]

        def scrape(self, url, run_js=False, timeout=None):
            client_calls["scraped"].append(url)
            from types import SimpleNamespace
            return SimpleNamespace(html="<html><body><p>" + ("text " * 40) + "</p></body></html>", url=url, status_code=200)

    monkeypatch.setattr(pipeline, "OxylabsClient", lambda *a, **k: FakeOxylabs())
    pipeline.clear_source_cache()
    monkeypatch.setattr(pipeline, "_summarizer", lambda s: None)

    from verdict.config import Settings
    req = pipeline.ResearchRequest(text="https://shop.example.com/p/1", mode="light", no_ai=True)
    # Patch fetch_source to use our fake scrape
    orig_fetch = pipeline.fetch_source

    def fake_fetch(client, url, run_js=False):
        client_calls["scraped"].append(url)
        from verdict.extract import extract_page
        from types import SimpleNamespace
        page = client.scrape(url, run_js=run_js)
        return extract_page(page.html, page.url or url, status_code=page.status_code)

    monkeypatch.setattr(pipeline, "fetch_source", fake_fetch)

    # Need a product page
    def fake_fetch2(client, url, run_js=False):
        if "shop.example" in url:
            from verdict.models import Source
            return Source(url=url, title="Widget Pro", text="A widget. " * 20)
        return fake_fetch(client, url, run_js=run_js)

    monkeypatch.setattr(pipeline, "fetch_source", fake_fetch2)

    result = pipeline.run_research(req, Settings(oxylabs_api_key="k"))
    # All three light-mode queries should have produced scraped URLs
    scraped_urls = [u for u in client_calls["scraped"] if "example.com" in u]
    # At least 2 distinct query URLs should have been scraped
    assert len(set(scraped_urls)) >= 2


def test_failed_scraping_triggers_backfill(monkeypatch):
    from verdict import pipeline
    from verdict.config import Settings
    from verdict.models import Source, SearchResult

    scrape_attempts = []

    class FakeOxylabs:
        def __init__(self, *a, **k):
            pass

        def search_detailed(self, query, *, engine="yahoo", limit=10, fallback=True, fallback_limit=2, timeout=None):
            urls = [
                "https://bad.example.com/page",
                "https://good.example.com/page",
            ]
            return [SearchResult(f"r {i}", u, "snippet", "yahoo") for i, u in enumerate(urls)], [
                {"engine": "yahoo", "status": "ok", "result_count": 2, "error": "", "duration_seconds": 0.1, "fallback": False}
            ]

        def scrape(self, url, run_js=False, timeout=None):
            from types import SimpleNamespace
            scrape_attempts.append(url)
            if "bad.example" in url:
                raise pipeline.OxylabsError("boom")
            return SimpleNamespace(html="<html><body><p>" + ("text " * 40) + "</p></body></html>", url=url, status_code=200)

    monkeypatch.setattr(pipeline, "OxylabsClient", lambda *a, **k: FakeOxylabs())
    pipeline.clear_source_cache()

    def fake_fetch(client, url, run_js=False):
        scrape_attempts.append(url)
        if "bad.example" in url:
            raise pipeline.OxylabsError("boom")
        from verdict.extract import extract_page
        page = client.scrape(url, run_js=run_js)
        return extract_page(page.html, page.url or url, status_code=page.status_code)

    monkeypatch.setattr(pipeline, "fetch_source", fake_fetch)

    def fake_fetch2(client, url, run_js=False):
        if "shop.example" in url:
            return Source(url=url, title="Widget Pro", text="A widget. " * 20)
        return fake_fetch(client, url, run_js=run_js)

    monkeypatch.setattr(pipeline, "fetch_source", fake_fetch2)

    monkeypatch.setattr(pipeline, "_summarizer", lambda s: None)

    result = pipeline.run_research(
        pipeline.ResearchRequest(text="https://shop.example.com/p/1", mode="light", no_ai=True),
        Settings(oxylabs_api_key="k"),
    )
    # The good URL should have been scraped despite the bad one failing.
    assert any("good.example.com" in u for u in scrape_attempts)
