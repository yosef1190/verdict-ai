"""Deterministic tests of retrieval stages, claim verification and score arithmetic."""

import pytest

from verdict.audited_report import render_audited
from verdict.claim_evidence import apply_verification, candidate_claims, score_claims
from verdict.models import Source
from verdict.source_accounting import SourceLedger, product_match, source_type


IDENTITY = "Apple MacBook Pro M6 14-inch 32GB 1TB nano-texture display"
PASSAGE = "The reviewer measured sustained performance during a long test."
URLS = [
    "https://www.rtings.com/review/m6",
    "https://www.notebookcheck.net/review/m6",
    "https://www.theverge.com/review/m6",
    "https://www.pcmag.com/review/m6",
]


def add(ledger, url, title=None, text=PASSAGE, primary=False, analyzed=True):
    title = title or f"{IDENTITY} review"
    record = ledger.discover(url, title, primary=primary)
    ledger.retrieved(record, Source(url, title, text))
    record.analyzed = analyzed
    return record


@pytest.mark.parametrize(("url", "title", "expected"), [
    ("https://apple.com/macbook-pro", "MacBook Pro", "manufacturer"),
    ("https://bestbuy.com/site/macbook", "MacBook Pro", "retailer"),
    ("https://amazon.com/product-reviews/B123", "Customer reviews", "customer"),
    ("https://discussions.apple.com/thread/123", "Owner discussion", "community"),
    ("https://rtings.com/review", "MacBook Pro review", "expert"),
    ("https://macrumors.com/news", "Apple announces a product", "news"),
    ("https://unrecognized.example/review", "MacBook Pro review", "unknown"),
])
def test_source_role_does_not_depend_on_extraction(url, title, expected):
    assert source_type(url, title, "", "Apple") == expected


def test_accounting_stages_and_syndication():
    ledger = SourceLedger(IDENTITY, "Apple", IDENTITY)
    primary = add(ledger, "https://apple.com/macbook-pro", primary=True)
    article = ("The reviewer measured sustained performance during a long test. "
               "The same article was distributed to another publication with permission "
               "and includes the original methodology, results, discussion and limitations.")
    first = add(ledger, URLS[0], text=article, analyzed=False)
    second = add(ledger, URLS[1], text=article)
    # Same extracted article on another domain, with the analyzed copy preferred.
    ledger.discover("https://rtings.com/review/m6?utm_source=test", "Duplicate URL")
    failed = ledger.discover("https://theverge.com/review/m6", f"{IDENTITY} review")
    failed.accessible = failed.retrieved = True
    failed.extraction_error = "No readable page content"
    untouched = ledger.discover("https://pcmag.com/review/m6", f"{IDENTITY} review")
    ledger.deduplicate()
    assert first.duplicate_of == second.id
    assert second.duplicate_of is None
    assert failed.source_type == "expert"
    assert untouched.accessible is None
    counts = ledger.counts()
    assert (counts["discovered"], counts["accessible"], counts["retrieved"],
            counts["analyzed"], counts["usable"]) == (5, 4, 4, 2, 0)
    assert counts["duplicates"] == 1
    assert primary.match == "exact"


def test_configuration_matching_is_conservative():
    assert product_match("MacBook Pro M6 review", "14-inch 32GB 1TB nano-texture display", IDENTITY) == "exact"
    assert product_match("MacBook Pro M6 review", "", IDENTITY) == "product"
    assert product_match("MacBook Pro review", "", IDENTITY) == "family"
    assert product_match("MacBook Pro M5 review", "", IDENTITY) == "mismatch"
    assert product_match("MacBook Pro M6 16GB review", "", IDENTITY) == "mismatch"
    assert product_match("Unrelated laptop", "", IDENTITY) == "uncertain"


def test_retrieval_and_extraction_failures_are_separate():
    ledger = SourceLedger(IDENTITY, "Apple", IDENTITY)
    blocked = ledger.discover(URLS[0], f"{IDENTITY} review")
    empty = ledger.discover(URLS[1], f"{IDENTITY} review")
    unavailable = ledger.discover(URLS[2], f"{IDENTITY} review")
    ledger.retrieval_failed(blocked, RuntimeError("target status 404"))
    ledger.retrieval_failed(empty, RuntimeError("No readable text"), extraction=True)
    ledger.retrieval_failed(unavailable, RuntimeError("provider authentication failed"))
    assert blocked.accessible is False and blocked.retrieval_error and not blocked.extraction_error
    assert empty.accessible and empty.retrieved and empty.extraction_error
    assert empty.source_type == "expert" and not empty.analyzed
    assert unavailable.accessible is None and unavailable.retrieval_error


def make_claim(ledger, ids, *, text="Sustained performance was strong.", dimension="performance",
               relation="supports", impact="positive"):
    claims = candidate_claims({"claims": [{
        "text": text, "section": "discovered", "dimension": dimension,
        "sources": [{"source_id": n, "quote": PASSAGE} for n in ids],
    }]}, ledger)
    apply_verification(claims, {"judgments": [
        {"claim_id": 1, "source_id": n, "relation": relation, "match": "exact",
         "classification": "independent_observation", "impact": impact} for n in ids
    ]}, ledger)
    return claims


def test_quotes_and_semantic_judgments_are_both_required():
    ledger = SourceLedger(IDENTITY, "Apple", IDENTITY)
    record = add(ledger, URLS[0])
    claims = candidate_claims({"claims": [{
        "text": "The battery lasts all day.", "section": "positive", "dimension": "usability",
        "sources": [{"source_id": record.id, "quote": "An invented quotation absent from the page."}],
    }]}, ledger)
    assert not claims[0].links
    apply_verification(claims, {"judgments": [{"claim_id": 1, "source_id": 1,
                       "relation": "supports", "match": "exact",
                       "classification": "independent_observation"}]}, ledger)
    assert ledger.counts()["usable"] == 0
    claims = make_claim(ledger, [record.id], relation="unrelated")
    assert claims[0].links[0].relation == "unrelated"
    assert ledger.counts()["independent_domains"] == 0


def test_configuration_claim_requires_exact_match():
    ledger = SourceLedger(IDENTITY, "Apple", IDENTITY)
    record = add(ledger, URLS[0], title="MacBook Pro M6 review")
    assert record.match == "product"
    claims = make_claim(ledger, [record.id], text="The 32GB configuration performs well.")
    assert claims[0].links[0].relation == "unrelated"
    assert ledger.counts()["usable"] == 0


@pytest.mark.parametrize(("n", "cap", "verdict"), [(0, 24, None), (1, 49, None), (2, 74, 74), (3, 100, 100)])
def test_score_ceiling_and_quality_are_separate(n, cap, verdict):
    ledger = SourceLedger(IDENTITY, "Apple", IDENTITY)
    # Distinct domains, distinct source pages. No customer sources are required.
    ids = [add(ledger, u).id for u in URLS[:n]]
    claims = make_claim(ledger, ids) if ids else []
    if ids:
        extra = make_claim(ledger, ids, text="The machine is comfortable to use.", dimension="usability")
        extra[0].id = 2
        claims.extend(extra)
    score = score_claims(claims, ledger)
    assert score["evidence_cap"] == cap
    assert score["evidence"] == min(score["evidence_raw"], cap)
    assert score["quality"] == (100 if n else None)
    assert score["verdict"] == verdict
    if n == 3:
        assert score["evidence_raw"] == 95


def test_seller_claims_and_unknowns_never_award_quality_points():
    ledger = SourceLedger(IDENTITY, "Apple", IDENTITY)
    record = add(ledger, "https://apple.com/macbook-pro", primary=True)
    claims = candidate_claims({"claims": [{
        "text": "The product has excellent performance.", "section": "positive",
        "dimension": "performance", "sources": [{"source_id": record.id, "quote": PASSAGE}],
    }]}, ledger)
    apply_verification(claims, {"judgments": [{"claim_id": 1, "source_id": record.id,
        "relation": "supports", "match": "exact", "classification": "manufacturer_claim",
        "impact": "positive"}]}, ledger)
    score = score_claims(claims, ledger)
    assert ledger.counts()["usable"] == 1
    assert ledger.counts()["independent_domains"] == 0
    assert score["dimension_scores"] == {}
    assert score["verdict"] is None


def test_conflicting_sources_do_not_award_quality_and_are_reported():
    ledger = SourceLedger(IDENTITY, "Apple", IDENTITY)
    ids = [add(ledger, u).id for u in URLS[:2]]
    claims = make_claim(ledger, ids)
    apply_verification(claims, {"judgments": [
        {"claim_id": 1, "source_id": n, "relation": "supports" if i == 0 else "contradicts",
         "match": "exact", "classification": "independent_observation", "impact": "positive"}
        for i, n in enumerate(ids)
    ]}, ledger)
    assert claims[0].disputed
    assert score_claims(claims, ledger)["dimension_scores"] == {}
    assert ledger.counts()["independent_domains"] == 2
    report, _ = render_audited(ledger, claims)
    assert "Conflicting evidence" in report
    assert "contradicts" in report and "supports" in report
    assert "No usable customer or community evidence" in report
    assert "https://www.rtings.com/review/m6" in report
    for heading in ("Verdict Snapshot", "Product Overview", "What We Discovered", "Positive Signals",
                    "Warning Signs", "Evidence Check", "Final Recommendation", "Sources"):
        assert heading in report


def test_malformed_model_json_fails_closed():
    ledger = SourceLedger(IDENTITY, "Apple", IDENTITY)
    add(ledger, URLS[0])
    assert candidate_claims({"claims": None}, ledger) == []
    claims = candidate_claims({"claims": [{"text": "Test", "section": [], "sources": 5}]}, ledger)
    assert claims == []
    apply_verification(claims, {"judgments": None}, ledger)
    assert score_claims(claims, ledger)["verdict"] is None


def test_medium_evidence_limits_verdict_even_with_three_domains():
    ledger = SourceLedger(IDENTITY, "Apple", IDENTITY)
    expert = add(ledger, URLS[0])
    news = [add(ledger, "https://reuters.com/article/m6", title=f"{IDENTITY} news"),
            add(ledger, "https://apnews.com/article/m6", title=f"{IDENTITY} news")]
    claims = candidate_claims({"claims": [
        {"text": text, "section": "discovered", "dimension": dimension,
         "sources": [{"source_id": record.id, "quote": PASSAGE}]}
        for text, dimension, record in [
            ("Performance was strong.", "performance", expert),
            ("The interface was responsive.", "usability", expert),
            ("One event was reported.", "", news[0]),
            ("Another event was reported.", "", news[1]),
        ]
    ]}, ledger)
    apply_verification(claims, {"judgments": [
        {"claim_id": c.id, "source_id": c.links[0].source_id, "relation": "supports",
         "match": "exact", "classification": "independent_observation" if c.id <= 2 else "news_report",
         "impact": "positive"} for c in claims
    ]}, ledger)
    score = score_claims(claims, ledger)
    assert ledger.counts()["independent_domains"] == 3
    assert score["quality"] == 100
    assert score["evidence"] == 68
    assert score["verdict_cap"] == 79
    assert score["verdict"] == 79


def test_multiple_pages_from_one_domain_do_not_increase_coverage():
    ledger = SourceLedger(IDENTITY, "Apple", IDENTITY)
    ids = [add(ledger, u).id for u in ("https://rtings.com/review/one",
                                      "https://www.rtings.com/review/two")]
    make_claim(ledger, ids)
    assert ledger.counts()["usable"] == 2
    assert ledger.counts()["independent_domains"] == 1
    assert score_claims(make_claim(ledger, ids), ledger)["evidence_cap"] == 49


@pytest.mark.parametrize("two_domains", [False, True])
def test_customer_quality_requires_independent_corroboration(two_domains):
    ledger = SourceLedger(IDENTITY, "Apple", IDENTITY)
    urls = ["https://reddit.com/r/apple/one",
            "https://forums.macrumors.com/two" if two_domains else "https://reddit.com/r/apple/two"]
    ids = [add(ledger, u).id for u in urls]
    claims = candidate_claims({"claims": [
        {"text": "Sustained performance was strong.", "section": "discovered",
         "dimension": "performance", "sources": [{"source_id": n, "quote": PASSAGE} for n in ids]}
    ]}, ledger)
    apply_verification(claims, {"judgments": [
        {"claim_id": 1, "source_id": n, "relation": "supports", "match": "exact",
         "classification": "customer_experience", "impact": "positive"} for n in ids
    ]}, ledger)
    assert ("performance" in score_claims(claims, ledger)["dimension_scores"]) == two_domains


def test_buying_inferences_do_not_inflate_coverage_or_quality():
    ledger = SourceLedger(IDENTITY, "Apple", IDENTITY)
    source = add(ledger, URLS[0])
    claims = candidate_claims({"claims": [
        {"text": "Consider it for sustained work.", "section": "consider", "dimension": "performance",
         "sources": [{"source_id": source.id, "quote": PASSAGE}]}
    ]}, ledger)
    apply_verification(claims, {"judgments": [
        {"claim_id": 1, "source_id": source.id, "relation": "supports", "match": "exact",
         "classification": "independent_observation", "impact": "positive"}
    ]}, ledger)
    assert claims[0].kind == "inference"
    assert ledger.counts()["independent_domains"] == 0
    assert score_claims(claims, ledger)["dimension_scores"] == {}


def test_confirmed_negative_reduces_quality_but_unknown_dimensions_do_not():
    ledger = SourceLedger(IDENTITY, "Apple", IDENTITY)
    ids = [add(ledger, u).id for u in URLS[:3]]
    claims = candidate_claims({"claims": [
        {"text": text, "section": "discovered", "dimension": dimension,
         "sources": [{"source_id": n, "quote": PASSAGE} for n in ids]}
        for text, dimension in [("Performance was strong.", "performance"),
                                ("Reliability was poor.", "reliability")]
    ]}, ledger)
    apply_verification(claims, {"judgments": [
        {"claim_id": c.id, "source_id": n, "relation": "supports", "match": "exact",
         "classification": "independent_observation", "impact": "positive" if c.id == 1 else "negative"}
        for c in claims for n in ids
    ]}, ledger)
    score = score_claims(claims, ledger)
    assert score["dimension_scores"] == {"performance": 100, "reliability": 0}
    assert score["quality_denominator"] == 65
    assert score["quality"] == score["verdict"] == 62
