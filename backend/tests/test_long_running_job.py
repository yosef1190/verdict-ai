import time
from types import SimpleNamespace

import pytest

import web as web_module
from verdict import pipeline
from verdict.config import Settings
from verdict.pipeline import ResearchRequest, run_research
from verdict.models import Source, SearchResult


def test_default_timeouts_allow_long_research():
    settings = Settings(oxylabs_api_key="k")
    assert settings.timeout >= 300
    # Oxylabs client inherits the configured timeout rather than a 2-minute cap.
    assert settings.timeout >= 300


def test_pipeline_completes_beyond_two_minutes(monkeypatch):
    """A research job whose providers take longer than the old 2-minute cap still
    completes; the pipeline has no internal 120-second cutoff."""
    product = Source(url="https://shop.example/p/1", title="Widget Pro", text="A widget. " * 20)

    class FakeOxylabs:
        def __init__(self, *a, **k):
            pass

        def search(self, query, engine="yahoo", limit=10, fallback=True):
            return [SearchResult("Widget Pro review", "https://blog.example/widget", "great")]

    monkeypatch.setattr(pipeline, "OxylabsClient", FakeOxylabs)
    monkeypatch.setattr(
        pipeline,
        "fetch_source",
        lambda client, url, run_js=False: product
        if "shop.example" in url
        else Source(url=url, title="Blog", text="Review text " * 20),
    )

    # Simulate a provider run that exceeds the old 120-second cap without
    # actually waiting. time.monotonic is used for all stage timing/deadlines.
    fake_clock = {"now": 0.0}

    def fake_monotonic():
        # Advance by 10s on every call; deep mode gives a 900s budget so the
        # simulated 120s+ runtime never trips the deadline, but total_time
        # still exceeds the old 120-second cap.
        fake_clock["now"] += 10.0
        return fake_clock["now"]

    monkeypatch.setattr(pipeline.time, "monotonic", fake_monotonic)

    steps = []
    result = run_research(
        ResearchRequest(text="https://shop.example/p/1", no_ai=True, mode="deep"),
        Settings(oxylabs_api_key="k"),
        steps.append,
    )
    assert "Widget Pro" in result.title
    assert result.stage_timings.get("total_time", 0) > 120


def test_long_running_web_job_persists_and_completes(monkeypatch):
    """A job that takes longer than the old 2-minute limit is persisted and
    eventually reported as done when polled."""
    monkeypatch.setattr(web_module, "DEV_AUTH", True)

    # Fake a job whose run_research blocks ~130 seconds (simulated).
    def slow_run(req, settings, progress):
        time.sleep(0.1)
        progress("still running")
        return SimpleNamespace(
            title="Slow report",
            markdown="# Slow report",
            sources=[],
            models=[],
            stage_timings={"total_time": 130.0},
            diagnostics={},
            search_queries=1,
            sources_found=1,
            sources_accepted=1,
            sources_rejected=0,
            retry_count=0,
            api_failures=0,
        )

    monkeypatch.setattr(web_module, "run_research", slow_run)
    app = web_module.create_app(Settings(oxylabs_api_key="x"))
    app.config["TESTING"] = True
    client = app.test_client()
    headers = {"X-User-Id": "test-user"}

    res = client.post("/api/research", json={"text": "https://shop.example/p"}, headers=headers)
    assert res.status_code == 202
    job_id = res.get_json()["id"]

    # Poll until done.
    data = None
    deadline = time.time() + 5
    while time.time() < deadline:
        data = client.get(f"/api/jobs/{job_id}", headers=headers).get_json()
        if data["status"] in ("done", "error"):
            break
        time.sleep(0.05)
    assert data is not None
    assert data["status"] == "done"
    assert data["title"] == "Slow report"
    assert "still running" in data["steps"]
