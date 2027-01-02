"""Holistic assessment tests using a fictional desk lamp and provider fixtures."""
import json
from types import SimpleNamespace

import pytest

import web
from verdict import pipeline
from verdict.claim_evidence import apply_verification, candidate_claims
from verdict.config import Settings
from verdict.judgment import assess_product, evidence_packet, validate_assessment
from verdict.models import ResearchPlan, SearchResult, Source
from verdict.openrouter_client import Completion
from verdict.source_accounting import SourceLedger
from verdict.summarizer import Summarizer

QUOTE = "The lamp delivered 800 lux at the desk during our test."
PRODUCT = "Acme Desk Lamp L300"


class FixtureProvider:
    def __init__(self, *, approved=True):
        self.approved = approved
        self.packets = []

    def complete(self, messages, **kwargs):
        prompt = messages[-1]["content"]
        if prompt.startswith("Extract up to 16"):
            pages = json.loads(prompt.split("\nPages: ", 1)[1])
            page = next(p for p in pages if p["type"] == "expert")
            data = {"claims": [
                {"text": "The tested lamp delivered 800 lux at the desk.", "section": "discovered",
                 "kind": "fact", "sources": [{"source_id": page["source_id"], "quote": QUOTE}]},
                {"text": "An unsupported claim about a battery.", "section": "positive", "kind": "fact",
                 "sources": [{"source_id": page["source_id"], "quote": "This passage does not exist."}]},
            ]}
        elif prompt.startswith("Independently assess each proposed"):
            pairs = json.loads(prompt.split("\nPairs: ", 1)[1])
            data = {"judgments": [{"claim_id": p["claim_id"], "source_id": p["source_id"],
                    "relation": "supports", "match": p["source_match"],
                    "classification": "independent_observation"} for p in pairs]}
        elif prompt.startswith("You are the product assessment editor"):
            packet, _ = json.JSONDecoder().raw_decode(prompt.split("\nEvidence: ", 1)[1])
            self.packets.append(packet)
            assert "unsupported claim about a battery" not in json.dumps(packet)
            data = {"score": 78, "confidence": "Medium", "recommendation": "Recommended with Reservations",
                    "rationale": [{"text": "The test measured 800 lux at the desk.", "claim_ids": [1]}],
                    "limitations": [], "confidence_reason": "A direct test is available, with limited coverage."}
        elif prompt.startswith("Review a proposed product assessment"):
            data = {"approved": self.approved, "issues": []}
        else:
            return Completion("Source summary", "fixture")
        return Completion(json.dumps(data), "fixture")


class FixtureSearch:
    def __init__(self, *args, **kwargs):
        pass

    def scrape(self, url, **kwargs):
        title = PRODUCT + (" review" if "rtings.com" in url else "")
        body = QUOTE if "rtings.com" in url else "The manufacturer lists this desk lamp for sale."
        return SimpleNamespace(url=url, status_code=200,
            html=f"<html><head><title>{title}</title></head><body><article><h1>{title}</h1><p>{body}</p></article></body></html>")

    def search_detailed(self, query, **kwargs):
        return [SearchResult(PRODUCT + " review", "https://rtings.com/review/l300", QUOTE)], []


class FixtureSummarizer(Summarizer):
    def derive_research_plan(self, source):
        return ResearchPlan(name=PRODUCT, brand="Acme", model="L300")


@pytest.mark.parametrize("mode", ["light", "medium", "deep"])
def test_full_pipeline_uses_same_judgment_in_each_tier(monkeypatch, mode):
    provider = FixtureProvider()
    monkeypatch.setattr(pipeline, "OxylabsClient", FixtureSearch)
    monkeypatch.setattr(pipeline, "_summarizer", lambda settings: FixtureSummarizer(provider, settings))
    pipeline.clear_source_cache()
    result = pipeline.run_research(pipeline.ResearchRequest(text="https://acme.com/l300", mode=mode),
                                   Settings(oxylabs_api_key="fixture", openrouter_api_key="fixture"))
    a = result.assessment
    assert a["score"] == 78 and a["recommendation"] == "Recommended with Reservations"
    assert a["confidence"] == "Medium" and a["rationale"][0]["source_ids"]
    assert result.diagnostics["assessment"] == a
    assert result.diagnostics["source_accounting"]["customer_community"] == 0
    assert "**Verdict Score: 78/100**" in result.markdown
    assert "unsupported claim about a battery" not in result.markdown
    assert provider.packets


def test_invalid_or_ungrounded_assessments_are_rejected():
    ledger = SourceLedger(PRODUCT, "Acme", PRODUCT)
    source = ledger.discover("https://rtings.com/review/l300", PRODUCT + " review")
    ledger.retrieved(source, Source(source.url, source.title, QUOTE))
    source.analyzed = True
    claims = candidate_claims({"claims": [{"text": "The lamp delivered 800 lux.",
        "section": "discovered", "sources": [{"source_id": source.id, "quote": QUOTE}]}]}, ledger)
    apply_verification(claims, {"judgments": [{"claim_id": 1, "source_id": source.id,
        "relation": "supports", "match": "product", "classification": "independent_observation"}]}, ledger)
    _, facts, ids = evidence_packet(claims, ledger)
    base = {"score": 75, "confidence": "Medium", "recommendation": "Recommended",
            "rationale": [{"text": "The lamp delivered 800 lux.", "claim_ids": [1]}],
            "limitations": [], "confidence_reason": "A direct test is available."}
    assert validate_assessment(base, facts, ids, claims)["score"] == 75
    for patch in ({"score": 101}, {"score": True}, {"score": None},
                  {"recommendation": "Buy now"}, {"confidence": "Certain"},
                  {"rationale": [{"text": "Invented.", "claim_ids": [999]}]}):
        assert validate_assessment({**base, **patch}, facts, ids, claims) is None
    assert assess_product(FixtureProvider(approved=False), claims, ledger)["score"] is None


def test_partial_and_conflicting_claims_are_not_scoring_facts():
    ledger = SourceLedger(PRODUCT, "Acme", PRODUCT)
    sources = []
    for url in ("https://rtings.com/review/l300", "https://pcmag.com/review/l300"):
        record = ledger.discover(url, PRODUCT + " review")
        ledger.retrieved(record, Source(url, record.title, QUOTE))
        record.analyzed = True
        sources.append(record)
    claims = candidate_claims({"claims": [
        {"text": "The lamp lasted 100 hours.", "section": "discovered",
         "sources": [{"source_id": sources[0].id, "quote": QUOTE}]},
        {"text": "The lamp delivered 800 lux.", "section": "discovered",
         "sources": [{"source_id": s.id, "quote": QUOTE} for s in sources]},
    ]}, ledger)
    apply_verification(claims, {"judgments": [
        {"claim_id": 1, "source_id": 1, "relation": "partial", "match": "product",
         "classification": "independent_observation"},
        {"claim_id": 2, "source_id": 1, "relation": "supports", "match": "product",
         "classification": "independent_observation"},
        {"claim_id": 2, "source_id": 2, "relation": "contradicts", "match": "product",
         "classification": "independent_observation"},
    ]}, ledger)
    packet, facts, all_ids = evidence_packet(claims, ledger)
    assert not facts and all_ids == {1, 2}
    assert "100 hours" not in json.dumps(packet)
    assert assess_product(FixtureProvider(), claims, ledger)["recommendation"] == "Inconclusive"


def test_review_rejects_unsupported_rationale_even_with_a_real_claim_id():
    ledger = SourceLedger(PRODUCT, "Acme", PRODUCT)
    record = ledger.discover("https://rtings.com/review/l300", PRODUCT + " review")
    ledger.retrieved(record, Source(record.url, record.title, QUOTE))
    record.analyzed = True
    claims = candidate_claims({"claims": [{"text": "The lamp delivered 800 lux.",
        "section": "discovered", "sources": [{"source_id": 1, "quote": QUOTE}]}]}, ledger)
    apply_verification(claims, {"judgments": [{"claim_id": 1, "source_id": 1,
        "relation": "supports", "match": "product", "classification": "independent_observation"}]}, ledger)
    assert assess_product(FixtureProvider(approved=False), claims, ledger)["score"] is None


def test_assessment_is_shared_by_job_snapshot_and_persistence(monkeypatch):
    assessment = {"version": 2, "score": None, "confidence": "Low", "recommendation": "Inconclusive",
                  "rationale": [], "limitations": [], "confidence_reason": "No verified findings."}
    written = []

    class Table:
        def __init__(self, name):
            self.name = name

        def upsert(self, data):
            written.append((self.name, data))
            return self

        def update(self, data):
            written.append((self.name, data))
            return self

        def upsert(self, data):
            written.append((self.name, data))
            return self

        def eq(self, *args):
            return self

        def execute(self):
            return None

    monkeypatch.setattr(web, "sb", SimpleNamespace(table=Table))
    job = web.Job(pipeline.ResearchRequest(text="https://acme.com/l300"), "fixture-user")
    job.status = "done"
    job.assessment = assessment
    assert job.snapshot()["assessment"] == assessment
    web._supabase_record_investigation(job)
    web._supabase_update_job(job.id, {"assessment": assessment})
    assert written[1][0] == "investigations" and written[1][1]["assessment"] == assessment
    assert written[2][0] == "research_jobs" and written[2][1]["assessment"] == assessment
