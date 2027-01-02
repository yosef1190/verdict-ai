"""Failure-path tests with fictional source passages and provider responses."""
import json

from verdict.audited_report import analyze_claims, render_audited
from verdict.claim_evidence import apply_verification, candidate_claims
from verdict.errors import ProvidersUnavailableError
from verdict.judgment import evidence_packet, unavailable
from verdict.models import SearchResult, Source
from verdict.openai_client import OpenAIClient, OpenAIUnavailableError
from verdict.openrouter_client import Completion
from verdict.gemini_client import GeminiClient, GeminiDailyQuotaError
from verdict.nvidia_client import NvidiaClient, NvidiaRetiredError
from verdict.pipeline import gather_search_sources
from verdict.source_accounting import SourceLedger, product_match
from tests.conftest import FakeResponse

PRODUCT = "Acme Desk Lamp L300"
PASSAGES = [f"The lamp test measured {n * 100} lux at the desk." for n in range(1, 8)]


def source_ledger():
    ledger = SourceLedger(PRODUCT, "Acme", PRODUCT)
    url = "https://rtings.com/review/l300"
    record = ledger.discover(url, PRODUCT + " review")
    ledger.retrieved(record, Source(url, PRODUCT + " review", "\n".join(PASSAGES)))
    return ledger, record


def test_partial_verification_preserves_only_checked_claims_for_scoring():
    ledger, record = source_ledger()

    class Provider:
        def complete(self, messages, **kwargs):
            prompt = messages[-1]["content"]
            if prompt.startswith("Extract up to 16"):
                data = {"claims": [{"text": f"Finding {i}", "section": "discovered",
                         "sources": [{"source_id": record.id, "quote": quote}]}
                        for i, quote in enumerate(PASSAGES, 1)]}
            else:
                pairs = json.loads(prompt.split("\nPairs: ", 1)[1])
                if pairs[0]["claim_id"] == 7:
                    raise ProvidersUnavailableError("OpenAI: HTTP 429 quota unavailable")
                data = {"judgments": [{"claim_id": p["claim_id"], "source_id": p["source_id"],
                         "relation": "supports", "match": "product",
                         "classification": "independent_observation"} for p in pairs]}
            return Completion(json.dumps(data), "fixture")

    claims, error = analyze_claims(Provider(), ledger)
    assert record.analyzed and record.usable and record.verification_status == "partial"
    assert "HTTP 429" in error and record.verification_error
    assert claims[-1].links[0].relation == "unverified"
    packet, facts, _ = evidence_packet(claims, ledger)
    assert facts == set(range(1, 7))
    assert "Finding 7" not in json.dumps(packet)
    report, _ = render_audited(ledger, claims, assessment=unavailable("Limited."), error=error)
    assert "Retrieved excerpts awaiting verification" not in report
    assert PASSAGES[-1] not in report and "Finding 7" not in report


def test_provider_outage_keeps_retrieved_source_without_verifying_it():
    ledger, record = source_ledger()

    class Down:
        def complete(self, *args, **kwargs):
            raise ProvidersUnavailableError("OpenAI: HTTP 429 quota unavailable")

    claims, error = analyze_claims(Down(), ledger)
    assert not claims and not record.analyzed and not record.usable
    assert record.analysis_status == "extraction_failed"
    assert "HTTP 429" in error
    report, _ = render_audited(ledger, claims, assessment=unavailable("Unavailable."), error=error)
    assert record.url in report and "unverified" in report
    assert ledger.counts()["usable"] == 0


def test_credit_balance_exhausted_is_fatal_for_openai():
    client = OpenAIClient("fixture")
    calls = []
    client.session.post = lambda *a, **kw: (calls.append(1) or FakeResponse(
        429, {"error": {"code": "credit_balance_exhausted", "type": "insufficient_quota"}}))
    try:
        client.complete([{"role": "user", "content": "test"}])
        assert False, "Expected quota failure"
    except OpenAIUnavailableError as exc:
        assert exc.fatal
    assert len(calls) == 1


def test_retrieval_does_not_fetch_unqueued_sources(monkeypatch):
    ledger = SourceLedger(PRODUCT, "Acme")
    results = [SearchResult(str(i), f"https://example.com/{i}") for i in range(6)]
    for result in results:
        ledger.discover(result.url, result.title)
    calls = []

    def fetch(client, url, **kwargs):
        calls.append(url)
        return Source(url, url, "Retrieved page text.")

    monkeypatch.setattr("verdict.pipeline.fetch_source", fetch)
    sources, _ = gather_search_sources(None, results, lambda _: None, count=2, ledger=ledger)
    assert len(sources) == len(calls) == ledger.counts()["retrieved"] == 2


def test_macbook_name_order_and_incomplete_configuration():
    target = "Apple MacBook Pro M6 14-inch 32GB 1TB nano-texture display"
    assert product_match("M6 MacBook Pro review", "", target) == "product"
    assert product_match("Apple MacBook Pro 14 M6 review", "", target) == "product"
    assert product_match("MacBook Pro M6 review", "14-inch 1TB nano-texture display", target) == "product"


def test_buying_advice_must_match_its_section():
    ledger, record = source_ledger()
    record.analyzed = True
    claims = candidate_claims({"claims": [
        {"text": "Consider it for sustained work.", "section": "consider",
         "sources": [{"source_id": record.id, "quote": PASSAGES[0]}]}
    ]}, ledger)
    judgment = {"claim_id": 1, "source_id": record.id, "relation": "supports",
                "match": "product", "classification": "independent_observation"}
    apply_verification(claims, {"judgments": [{**judgment, "advice_alignment": "misaligned"}]}, ledger)
    assert claims[0].links[0].relation == "unrelated"
    apply_verification(claims, {"judgments": [{**judgment, "advice_alignment": "aligned"}]}, ledger)
    assert claims[0].links[0].relation == "supports"


def test_retired_and_daily_limited_models_are_skipped():
    gemini = GeminiClient("fixture", models=["first", "second"])
    calls = []

    def gemini_post(url, **kwargs):
        calls.append(url)
        return FakeResponse(429, {"error": {"details": [{"quotaId": "RequestsPerDayPerProject"}]}})

    gemini.session.post = gemini_post
    for _ in range(2):
        try:
            gemini.complete([{"role": "user", "content": "test"}])
            assert False
        except GeminiDailyQuotaError:
            pass
    assert len(calls) == 2

    nvidia = NvidiaClient("fixture", models=["retired"])
    calls = []
    nvidia.session.post = lambda *a, **kw: (calls.append(1) or FakeResponse(410, {}))
    for _ in range(2):
        try:
            nvidia.complete([{"role": "user", "content": "test"}])
            assert False
        except NvidiaRetiredError:
            pass
    assert len(calls) == 1
