import pytest


@pytest.fixture(autouse=True)
def isolate_web_credentials(monkeypatch):
    """Keep tests away from a developer's live Supabase and relay settings."""
    import web

    monkeypatch.setattr(web, "sb", None)
    monkeypatch.setattr(web, "RELAY_SECRET", "")
    monkeypatch.setattr(web, "DEV_AUTH", False)


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text
        self.ok = 200 <= status_code < 400
        self.headers = {}

    def json(self):
        if self._payload is None:
            raise ValueError("not JSON")
        return self._payload

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError(f"HTTP {self.status_code}")
