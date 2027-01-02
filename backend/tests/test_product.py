import json

from verdict.models import Source, SourceSummary
from verdict.product import (
    clean_product_title,
    fallback_search_query,
    finalize_search_query,
    same_page,
)
from verdict.summarizer import Summarizer
from verdict.config import Settings
from verdict.openrouter_client import Completion
from verdict.verdict_prompt import VERDICT_SYSTEM_PROMPT


class FakeClient:
    def __init__(self, text):
        self.text = text
        self.calls = []

    def complete(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        return Completion(self.text, "fake/model")


def test_clean_product_title_removes_store_price_and_category():
    title = "Amazon.com: Sony WH-1000XM5 Wireless Headphones - Black : Electronics"

    assert (
        clean_product_title(title)
        == "Sony WH-1000XM5 Wireless Headphones - Black"
    )


def test_fallback_query_uses_product_title():
    source = Source(
        url="https://www.amazon.com/dp/B09XS7JWHH",
        title="Sony WH-1000XM5 Wireless Noise Canceling Headphones",
        text="Product details",
    )

    assert fallback_search_query(source) == (
        "Sony WH-1000XM5 Wireless Noise Canceling Headphones review"
    )


def test_fallback_query_uses_search_url_keywords():
    source = Source(
        url="https://www.amazon.com/s?k=sony+wh-1000xm5",
        title="Amazon.com",
        text="Search results",
    )

    assert fallback_search_query(source) == "sony wh-1000xm5 review"


def test_fallback_query_uses_url_slug_for_store_listing():
    source = Source(
        url="https://www.walmart.com/ip/Sony-WH-1000XM5-Wireless-Headphones/123456789",
        title="",
        text="Product details",
    )

    assert fallback_search_query(source) == (
        "Sony WH 1000XM5 Wireless Headphones review"
    )


def test_finalize_query_does_not_duplicate_review():
    assert finalize_search_query("Sony XM5 review") == "Sony XM5 review"
    assert finalize_search_query("  Sony XM5  ") == "Sony XM5 review"


def test_same_page_ignores_tracking_host_prefix_and_trailing_slash():
    assert same_page(
        "https://www.example.com/product/abc/?ref=home",
        "https://example.com/product/abc",
    )
    assert not same_page(
        "https://example.com/product/abc",
        "https://example.com/product/xyz",
    )


def test_same_page_matches_amazon_asin_across_url_shapes():
    assert same_page(
        "https://www.amazon.com/dp/B09XS7JWHH",
        "https://amazon.com/Sony-WH-1000XM5/dp/B09XS7JWHH/ref=sr_1_1",
    )
    assert same_page(
        "https://www.amazon.com/clp/B09XS7JWHH",
        "https://www.amazon.com/dp/B09XS7JWHH",
    )


def test_derive_research_plan_prompts_use_the_page_text():
    plan_json = json.dumps(
        {
            "product": {"name": "Sony WH-1000XM5", "brand": "Sony"},
            "important_claims": [],
            "research_queries": ["Sony WH-1000XM5 honest reviews"],
        }
    )
    client = FakeClient(plan_json)
    summarizer = Summarizer(client, Settings(max_chars=1000))
    source = Source(
        url="https://example.com/xm5",
        title="Sony WH-1000XM5",
        text="Noise canceling headphones with 30 hour battery life.",
    )

    plan = summarizer.derive_research_plan(source)

    assert plan.queries == ["Sony WH-1000XM5 honest reviews"]
    prompt = "\n".join(message["content"] for message in client.calls[-1][0])
    assert "Sony WH-1000XM5" in prompt
    assert "Noise canceling headphones" in prompt


def compact_payload():
    from verdict.scoring import SCORE_WEIGHTS
    return {
        "snapshot": {"text": "Check the fit before buying.", "sources": [1], "basis": "inference"},
        "overview": [{"text": "The seller lists the product.", "sources": [1], "basis": "seller"}],
        "discovered": [], "positive": [], "warnings": [],
        "decision": {"consider": None, "avoid": None, "before": None},
        "score_reasons": {},
        "scores": {group: {key: maximum for key, maximum in weights.items()}
                   for group, weights in SCORE_WEIGHTS.items()},
    }


def test_build_product_report_uses_structured_prompt_and_sources():
    client = FakeClient(json.dumps(compact_payload()))
    summarizer = Summarizer(client, Settings(max_chars=1000))
    summaries = [SourceSummary("Product", "https://shop.example.com/xm5", "Seller claims")]
    report = summarizer.build_product_report("Sony WH-1000XM5", "review", summaries,
                                             product_url=summaries[0].url)
    assert report.startswith("# Verdict Snapshot")
    assert "**Recommendation: Inconclusive**" in report
    assert "**Confidence: Low**" in report
    assert "No usable evidence found" in report
    assert "https://shop.example.com/xm5" in report
    messages, kwargs = client.calls[0]
    from verdict.compact_report import COMPACT_SYSTEM_PROMPT
    assert messages[0]["content"] == COMPACT_SYSTEM_PROMPT
    assert "Role: Primary product page (seller claims)" in messages[1]["content"]
    assert kwargs["max_tokens"] == 4000


def test_incomplete_product_report_retries_then_fails_closed():
    client = FakeClient('{"scores": {"product_credibility": {}}}')
    summarizer = Summarizer(client, Settings())
    report = summarizer.build_product_report(
        "Widget", "review", [SourceSummary("Product", "https://shop.example/p", "Seller claims")],
        product_url="https://shop.example/p",
    )
    assert len(client.calls) == 2
    assert "Verdict Score: Unavailable" in report
    assert "Recommendation: Inconclusive" in report
    assert summarizer.last_calibration["totals"] is None
