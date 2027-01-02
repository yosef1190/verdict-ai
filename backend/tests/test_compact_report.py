import json

from verdict.compact_report import parse_compact_json, render_compact
from verdict.evidence import annotate_source, evidence_coverage
from verdict.models import SearchResult, Source, SourceSummary
from verdict.pipeline import gather_search_sources
from verdict.product import build_research_queries, same_page
from verdict.scoring import SCORE_WEIGHTS, calibrate_scores, compute_score_totals


def scores():
    return {group: dict(weights) for group, weights in SCORE_WEIGHTS.items()}


def assess(url, title, text, product_url="https://shop.example/p"):
    source = Source(url=url, title=title, text=text)
    summary = SourceSummary(title, url, text)
    return annotate_source(summary, source, product_url=product_url,
                           product_name="Apple MacBook Air 15-inch M3")


def test_listing_is_never_independent_and_verified_reviews_need_a_review_page():
    listing = assess("https://www.amazon.com/dp/B012345678", "MacBook Air 15-inch M3",
                     "Customer reviews. Verified purchase. I used it daily.")
    review = assess("https://www.amazon.com/product-reviews/B012345678", "MacBook Air 15-inch M3",
                    "Customer reviews. Verified purchase. I used it daily.")
    assert listing.source_kind == "Seller / retailer information"
    assert review.source_kind == "Verified purchaser reviews"
    assert not same_page(listing.url, review.url)
    assert evidence_coverage([listing, review])["customer_count"] == 1


def test_unmatched_configuration_and_partial_pages_do_not_count():
    wrong = assess("https://www.rtings.com/review", "MacBook Pro 16-inch M2 review",
                   "We measured battery life.")
    partial = SourceSummary("Review", "https://www.theverge.com/review", "snippet",
                            error="fetch failed", source_kind="Independent expert reviews")
    assert wrong.identity_match == "uncertain"
    coverage = evidence_coverage([wrong, partial])
    assert coverage["independent_count"] == 0


def test_model_code_must_match_the_fetched_page():
    source = Source("https://www.cnet.com/review", "Sony headphones review",
                    "We tested the Sony WH-1000XM4.")
    summary = annotate_source(SourceSummary(source.title, source.url, source.text), source,
                              product_url="https://shop.example/p", product_name="Sony WH-1000XM5")
    assert summary.identity_match == "uncertain"
    assert evidence_coverage([summary])["independent_count"] == 0


def test_score_caps_are_applied_after_averaging_and_explained():
    raw = compute_score_totals(scores())
    for independent, professional, customer in ((0, 0, 0), (1, 1, 0), (2, 2, 1), (6, 3, 0), (6, 3, 1)):
        adjusted, info = calibrate_scores(raw, {
            "independent_count": independent, "professional_count": professional,
            "customer_count": customer, "unique_domains": independent,
        })
        assert adjusted["verdict"] <= info["verdict_cap"]
        assert adjusted["verdict"] <= adjusted["evidence_strength"] + 25
        assert adjusted["product_credibility"] <= info["credibility_cap"]
        if not customer:
            assert adjusted["verdict"] <= 74
    assert calibrate_scores(raw, {"independent_count": 0, "professional_count": 0,
                                  "customer_count": 0, "unique_domains": 0})[1]["inconclusive"]


def test_compact_report_rejects_invalid_references_and_labels_seller_claims():
    source = assess("https://www.apple.com/macbook-air", "Apple MacBook Air 15-inch M3",
                    "Apple lists a battery claim.", "https://www.apple.com/macbook-air")
    payload = {
        "scores": scores(),
        "score_reasons": {}, "decision": {},
        "snapshot": {"text": "Buy now", "sources": [99], "basis": "verified"},
        "overview": [{"text": "Apple lists a battery claim.", "sources": [1], "basis": "seller"}],
        "positive": [{"text": "Excellent battery.", "sources": [1], "basis": "independent"}],
        "warnings": [{"text": "A warning", "sources": [99], "basis": "customer"}],
        "discovered": [],
    }
    assert parse_compact_json(json.dumps(payload))
    assert parse_compact_json('{"scores": {}}') is None
    report, calibration = render_compact(payload, [source], product_url=source.url,
                                          coverage=evidence_coverage([source], source.url))
    assert calibration["inconclusive"]
    assert "Seller or manufacturer claim" in report
    assert "Excellent battery" not in report
    assert "[99]" not in report
    assert "No independently supported advantages" in report
    assert report.count("## Sources") == 1


def test_first_four_queries_cover_distinct_evidence_needs():
    source = Source("https://shop.example/p", "Apple MacBook Air 15-inch M3", "Product")
    queries, categories = build_research_queries(source, max_queries=8)
    assert len(queries) >= 4
    for category in ("independent_review", "professional_testing", "customer_complaints", "community_experience"):
        assert categories[category][0] in queries[:4]
    assert "site:reddit.com" in queries[3]


def test_failed_scrape_does_not_consume_successful_source_slot(monkeypatch):
    from verdict import pipeline
    from verdict.errors import OxylabsError

    def fetch(_client, url, **_kwargs):
        if "bad" in url:
            raise OxylabsError("unavailable")
        return Source(url, "Review", "Full page")

    monkeypatch.setattr(pipeline, "fetch_source", fetch)
    results = [SearchResult("Bad", "https://bad.example/p", "snippet"),
               SearchResult("Good", "https://good.example/p", "snippet")]
    sources, failures = gather_search_sources(None, results, lambda _: None, count=1)
    assert len(failures) == 1
    assert sources[0].url == "https://good.example/p"
    assert not sources[0].error
