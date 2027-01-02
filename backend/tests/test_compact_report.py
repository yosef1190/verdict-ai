from verdict.evidence import annotate_source, evidence_coverage
from verdict.models import SearchResult, Source, SourceSummary
from verdict.pipeline import gather_search_sources
from verdict.product import build_research_queries, same_page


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
