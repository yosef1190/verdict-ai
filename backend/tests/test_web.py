import logging
import time
from types import SimpleNamespace

import pytest

import web as web_module
from verdict.config import Settings
from verdict.errors import VerdictError
from verdict.pipeline import RESEARCH_MODES, ResearchResult


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(web_module, "DEV_AUTH", True)
    app = web_module.create_app(Settings(oxylabs_api_key="x", openrouter_api_key="y"))
    app.config["TESTING"] = True
    return app.test_client()


def wait_for(client, job_id, timeout=5, headers=None):
    deadline = time.time() + timeout
    while time.time() < deadline:
        data = client.get(f"/api/jobs/{job_id}", headers=headers or AUTH).get_json()
        if data["status"] in ("done", "error"):
            return data
        time.sleep(0.02)
    raise AssertionError("job did not finish")


AUTH = {"X-User-Id": "test-user"}


def test_index_renders(client):
    res = client.get("/")
    assert res.status_code == 200
    body = res.get_json()
    assert body["name"] == "Verdict research API"
    assert "light" in body["modes"]


def test_status_exposes_all_research_modes_without_credit_costs(client):
    res = client.get("/api/status")
    assert res.status_code == 200
    body = res.get_json()
    assert set(body["modes"]) == set(RESEARCH_MODES)
    assert all("credits" not in mode for mode in body["modes"].values())


def test_research_requires_login(client):
    res = client.post("/api/research", json={"text": "https://a.com"})
    assert res.status_code == 401
    assert res.get_json()["error"] == "Please log in to run research."


def test_rejects_empty_input(client):
    res = client.post("/api/research", json={"text": "  "}, headers=AUTH)
    assert res.status_code == 400


def test_all_modes_are_unrestricted_for_any_authenticated_user(client, monkeypatch):
    def fake(req, settings, progress):
        return ResearchResult("Widget review", "# Widget", mode=req.mode)

    monkeypatch.setattr(web_module, "run_research", fake)
    for user in ("fresh-user", "another-user"):
        for mode in ("light", "medium", "deep"):
            res = client.post(
                "/api/research",
                json={"text": "https://shop.example/p", "mode": mode},
                headers={"X-User-Id": user},
            )
            assert res.status_code == 202
            body = res.get_json()
            assert body["mode"] == mode
            assert "cost" not in body
            data = wait_for(client, body["id"], headers={"X-User-Id": user})
            assert data["status"] == "done"
            assert "cost" not in data


def test_monetization_endpoints_are_removed(client):
    removed = [
        ("get", "/api/wallet"),
        ("get", "/api/transactions"),
        ("get", "/api/pricing"),
        ("post", "/api/pricing/quote"),
        ("post", "/api/checkout/credits"),
        ("post", "/api/checkout/subscription"),
        ("post", "/api/checkout/confirm"),
        ("post", "/api/subscription/cancel"),
        ("post", "/api/subscription/portal"),
        ("post", "/api/subscriptions/allocate"),
        ("post", "/api/admin/reconcile-payments"),
        ("post", "/api/admin/sweep-reservations"),
        ("post", "/api/webhooks/stripe"),
    ]
    for method, path in removed:
        assert getattr(client, method)(path, headers=AUTH).status_code == 404


def test_job_success_reports_progress_and_sanitizes_html(client, monkeypatch):
    def fake(req, settings, progress):
        progress("step one")
        progress("step two")
        return ResearchResult(
            "Widget review",
            "# Widget\n\n<script>alert(1)</script>\n\n[bad](javascript:alert(1)) [ok](https://example.com)",
            [{"title": "t", "url": "https://example.com", "partial": False}],
            ["m"],
        )

    monkeypatch.setattr(web_module, "run_research", fake)
    job_id = client.post(
        "/api/research", json={"text": "https://shop.example/p"}, headers=AUTH
    ).get_json()["id"]
    data = wait_for(client, job_id)

    assert data["status"] == "done"
    assert data["steps"] == ["step one", "step two"]
    assert data["title"] == "Widget review"
    assert "<script>" not in data["html"]
    assert "href=\"javascript" not in data["html"]
    assert 'href="https://example.com"' in data["html"]


def test_client_cannot_force_js_rendering(client, monkeypatch):
    captured = {}

    def fake(req, settings, progress):
        captured["render"] = req.render
        return ResearchResult("Widget review", "# Widget")

    monkeypatch.setattr(web_module, "run_research", fake)
    res = client.post(
        "/api/research",
        json={"text": "https://shop.example/p", "render": True},
        headers=AUTH,
    )
    assert res.status_code == 202
    wait_for(client, res.get_json()["id"])
    assert captured["render"] is False


def test_queue_failure_returns_500_without_billing_side_effects(client, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("queue down")

    monkeypatch.setattr(client.application.config["POOL"], "submit", boom)
    res = client.post(
        "/api/research",
        json={"text": "https://shop.example/p", "mode": "medium"},
        headers=AUTH,
    )
    assert res.status_code == 500


def test_poll_since_returns_only_new_steps(client, monkeypatch):
    def fake(req, settings, progress):
        for i in range(3):
            progress(f"s{i}")
        return ResearchResult("t", "# t")

    monkeypatch.setattr(web_module, "run_research", fake)
    job_id = client.post("/api/research", json={"text": "https://shop.example/p"}, headers=AUTH).get_json()["id"]
    wait_for(client, job_id)
    data = client.get(f"/api/jobs/{job_id}?since=2", headers=AUTH).get_json()
    assert data["steps"] == ["s2"]
    assert data["step_count"] == 3


def test_verdict_error_is_shown_to_user(client, monkeypatch):
    def fake(req, settings, progress):
        raise VerdictError("Every page failed")

    monkeypatch.setattr(web_module, "run_research", fake)
    job_id = client.post("/api/research", json={"text": "https://a.com"}, headers=AUTH).get_json()["id"]
    data = wait_for(client, job_id)
    assert data["status"] == "error"
    assert data["error"] == "Every page failed"


def test_unexpected_error_hides_internals(client, monkeypatch):
    def fake(req, settings, progress):
        raise RuntimeError("secret internal detail with key sk-123")

    monkeypatch.setattr(web_module, "run_research", fake)
    job_id = client.post("/api/research", json={"text": "https://a.com"}, headers=AUTH).get_json()["id"]
    data = wait_for(client, job_id)
    assert data["status"] == "error"
    assert "sk-123" not in data["error"]


def test_unknown_job_404(client):
    assert client.get("/api/jobs/doesnotexist", headers=AUTH).status_code == 404


def test_jobs_require_login(client):
    assert client.get("/api/jobs/anything").status_code == 401


def test_forwarded_user_requires_relay_secret(client, monkeypatch):
    monkeypatch.setattr(web_module, "RELAY_SECRET", "s3cret")
    assert client.get("/api/jobs/anything", headers={"X-User-Id": "victim"}).status_code == 401
    res = client.get(
        "/api/jobs/anything", headers={"X-User-Id": "victim", "X-Relay-Secret": "s3cret"}
    )
    assert res.status_code == 404


def test_supabase_user_is_converted_to_dict(client, monkeypatch):
    class FakeAuth:
        def get_user(self, token):
            return SimpleNamespace(user=SimpleNamespace(id="sb-user", email="user@example.com"))

    monkeypatch.setattr(web_module, "sb", SimpleNamespace(auth=FakeAuth()))
    with client.application.test_request_context(headers={"Authorization": "Bearer any-token"}):
        assert web_module._user_from_request() == {"id": "sb-user", "email": "user@example.com"}


def test_auth_failures_log_reason_without_token(client, monkeypatch, caplog):
    monkeypatch.setattr(web_module, "sb", SimpleNamespace(auth=SimpleNamespace(get_user=lambda token: None)))
    monkeypatch.setattr(web_module, "RELAY_SECRET", "expected")

    with caplog.at_level(logging.WARNING):
        with client.application.test_request_context(headers={"Authorization": "Bearer secret-token"}):
            assert web_module._user_from_request() is None
    assert "token rejected" in caplog.text.lower()
    assert "secret-token" not in caplog.text

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        with client.application.test_request_context(headers={"X-User-Id": "someone", "X-Relay-Secret": "wrong"}):
            assert web_module._user_from_request() is None
    assert "relay secret mismatch" in caplog.text.lower()
    assert "wrong" not in caplog.text

    monkeypatch.setattr(web_module, "RELAY_SECRET", "")
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        with client.application.test_request_context(headers={"X-User-Id": "someone"}):
            assert web_module._user_from_request() is None
    assert "relay secret missing" in caplog.text.lower()


def test_header_auth_fails_closed_without_dev_flag(client, monkeypatch):
    monkeypatch.setattr(web_module, "sb", None)
    monkeypatch.setattr(web_module, "RELAY_SECRET", "")
    monkeypatch.setattr(web_module, "DEV_AUTH", False)
    with client.application.test_request_context(headers={"X-User-Id": "someone"}):
        assert web_module._user_from_request() is None


def test_header_auth_allowed_with_dev_flag(client, monkeypatch):
    monkeypatch.setattr(web_module, "sb", None)
    monkeypatch.setattr(web_module, "RELAY_SECRET", "")
    monkeypatch.setattr(web_module, "DEV_AUTH", True)
    with client.application.test_request_context(headers={"X-User-Id": "dev-user"}):
        assert web_module._user_from_request() == {"id": "dev-user"}


def test_job_is_private_to_its_owner(client, monkeypatch):
    def fake(req, settings, progress):
        return ResearchResult("t", "# t")

    monkeypatch.setattr(web_module, "run_research", fake)
    job_id = client.post(
        "/api/research", json={"text": "https://a.com"}, headers={"X-User-Id": "owner"}
    ).get_json()["id"]
    wait_for(client, job_id, headers={"X-User-Id": "owner"})
    res = client.get(f"/api/jobs/{job_id}", headers={"X-User-Id": "intruder"})
    assert res.status_code == 404


def test_supabase_url_is_normalized_to_the_project_base():
    normalize = web_module._normalize_supabase_url
    assert normalize("https://proj.supabase.co") == "https://proj.supabase.co"
    assert normalize("https://proj.supabase.co/") == "https://proj.supabase.co"
    assert normalize("https://proj.supabase.co/rest/v1") == "https://proj.supabase.co"
    assert normalize("https://proj.supabase.co/rest/v1/") == "https://proj.supabase.co"
    assert normalize("  https://proj.supabase.co/auth/v1  ") == "https://proj.supabase.co"
    assert normalize("") == ""
