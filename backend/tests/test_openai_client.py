import pytest

from verdict.config import Settings
from verdict.errors import OpenAIError
from verdict.llm import FallbackClient, ai_available, build_llm
from verdict.openai_client import OpenAIClient, OpenAIUnavailableError
from verdict.openrouter_client import Completion
from tests.conftest import FakeResponse

MESSAGES = [{"role": "system", "content": "Return JSON"}, {"role": "user", "content": "Review evidence"}]


def test_openai_request_and_response():
    client = OpenAIClient("test-key")
    calls = []

    def post(url, json=None, timeout=None):
        calls.append((url, json))
        return FakeResponse(200, {"model": "gpt-6.1-terra", "choices": [
            {"finish_reason": "stop", "message": {"content": "  result  "}}]})

    client.session.post = post
    result = client.complete(MESSAGES, max_tokens=700)
    assert result == Completion("result", "gpt-6.1-terra")
    assert calls[0][0] == "https://api.openai.com/v1/chat/completions"
    assert calls[0][1]["messages"] == MESSAGES
    assert calls[0][1]["max_completion_tokens"] == 700
    assert calls[0][1]["reasoning_effort"] == "none"
    assert client.session.headers["Authorization"] == "Bearer test-key"


@pytest.mark.parametrize("status,code", [(401, "invalid_api_key"), (403, "denied"), (429, "insufficient_quota")])
def test_unavailable_openai_falls_back_without_repeating(status, code):
    client = OpenAIClient("test-key")
    calls = []

    def post(*args, **kwargs):
        calls.append(1)
        return FakeResponse(status, {"error": {"code": code}})

    client.session.post = post

    class Backup:
        def complete(self, *args, **kwargs):
            return Completion("fallback", "backup")

    chain = FallbackClient([("OpenAI", client), ("Backup", Backup())])
    assert chain.complete(MESSAGES).text == "fallback"
    assert chain.complete(MESSAGES).text == "fallback"
    assert len(calls) == 1


def test_openai_rejects_truncated_output():
    client = OpenAIClient("test-key", model="custom-model")
    client.session.post = lambda *a, **kw: FakeResponse(200, {"choices": [
        {"finish_reason": "length", "message": {"content": "partial"}}]})
    with pytest.raises(OpenAIError, match="token budget"):
        client.complete(MESSAGES)


def test_openai_reads_server_environment_and_is_a_fallback(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", " test-key ")
    monkeypatch.setenv("OPENAI_MODEL", "custom-model")
    settings = Settings.from_env(nvidia_api_key="n", gemini_api_key="g", openrouter_api_key="r")
    assert settings.openai_api_key == "test-key"
    assert settings.openai_model == "custom-model"
    assert ai_available(settings)
    assert build_llm(settings).names == ["Gemini", "OpenAI", "NVIDIA", "OpenRouter"]


def test_missing_openai_key_is_unavailable():
    with pytest.raises(OpenAIUnavailableError):
        OpenAIClient("")
