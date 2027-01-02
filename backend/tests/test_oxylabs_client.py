import pytest

from verdict.errors import OxylabsError
from verdict.oxylabs_client import OxylabsClient
from tests.conftest import FakeResponse


def make_client():
    return OxylabsClient("test-token", retries=0)


def test_scrape_supports_webapi_results_shape():
    client = make_client()
    client.session.post = lambda *args, **kwargs: FakeResponse(
        200,
        {
            "state": "done",
            "results": [
                {
                    "html": "<html><body>hello</body></html>",
                    "metadata": {
                        "url": "https://example.com/",
                        "statuses": {"http_request": {"code": 200}},
                    },
                }
            ],
        },
    )

    result = client.scrape("https://example.com")

    assert result.html == "<html><body>hello</body></html>"
    assert result.status_code == 200
    assert result.url == "https://example.com/"


def test_scrape_supports_legacy_content_shape():
    client = make_client()
    client.session.post = lambda *args, **kwargs: FakeResponse(
        200,
        {
            "results": [
                {
                    "content": "<html>legacy</html>",
                    "status_code": 200,
                    "url": "https://example.org/",
                }
            ]
        },
    )

    result = client.scrape("https://example.org")

    assert result.html == "<html>legacy</html>"
    assert result.url == "https://example.org/"


def test_scrape_raises_on_target_error_status():
    client = make_client()
    client.session.post = lambda *args, **kwargs: FakeResponse(
        200,
        {
            "results": [
                {
                    "html": "<html>blocked</html>",
                    "metadata": {
                        "url": "https://example.com/",
                        "statuses": {"http_request": {"code": 403}},
                    },
                }
            ]
        },
    )

    with pytest.raises(OxylabsError, match="target status 403"):
        client.scrape("https://example.com")


def test_scrape_raises_on_api_error():
    client = make_client()
    client.session.post = lambda *args, **kwargs: FakeResponse(
        401, {"message": "Invalid credentials"}
    )

    with pytest.raises(OxylabsError, match="401"):
        client.scrape("https://example.com")


def test_missing_key_is_rejected():
    with pytest.raises(OxylabsError, match="OXYLABS_API_KEY"):
        OxylabsClient("")


def test_search_uses_search_api_and_preserves_attribution():
    client = make_client()
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        return FakeResponse(200, {"state": "done", "results": [
            {"title": "Hands-on review", "url": "https://example.org/review", "outline": ["Test results", "Battery"]},
            {"title": "Duplicate", "url": "https://example.org/review"},
            {"title": "Invalid", "url": "javascript:alert(1)"},
        ]})

    client.session.post = post
    results, attempts = client.search_detailed("product review", limit=7)
    assert calls[0][0] == "https://webapi.oxylabs.io/v1/search"
    assert calls[0][1]["json"] == {"query": "product review", "max_results": 7}
    assert len(results) == 1 and results[0].snippet == "Test results Battery"
    assert results[0].query == "product review"
    assert attempts[0]["engine"] == "oxylabs_search"


def test_search_falls_back_to_existing_scraped_engine():
    client = make_client()
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        if url == client.search_endpoint:
            return FakeResponse(401, {"message": "Unauthorized"})
        return FakeResponse(200, {"results": [{"html": '<html><a href="https://example.org/review"><h3>Review</h3></a></html>'}]})

    client.session.post = post
    # Exercise the fallback without depending on a particular engine's HTML.
    from unittest.mock import patch
    from verdict.models import SearchResult
    with patch("verdict.oxylabs_client.parse_search_results", return_value=[SearchResult("Review", "https://example.org/review")]):
        results, attempts = client.search_detailed("product", engine="yahoo")
    assert len(calls) == 2
    assert results[0].url == "https://example.org/review"
    assert attempts[0]["status"] == "error" and attempts[1]["status"] == "ok"
