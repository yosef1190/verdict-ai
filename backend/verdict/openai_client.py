"""OpenAI Chat Completions provider for the research pipeline."""
from __future__ import annotations

import time

import requests

from .config import DEFAULT_OPENAI_MODEL, OPENAI_CHAT_ENDPOINT
from .errors import OpenAIError
from .openrouter_client import Completion, _content_from_payload


class OpenAIUnavailableError(OpenAIError):
    """Credentials or account quota prevent further requests in this run."""

    fatal = True


def _error_code(response: requests.Response) -> tuple[str, str]:
    try:
        data = response.json()
    except ValueError:
        return "", ""
    error = data.get("error") if isinstance(data, dict) else None
    return (str(error.get("code") or ""), str(error.get("type") or "")) if isinstance(error, dict) else ("", "")


class OpenAIClient:
    def __init__(self, api_key: str, *, model: str = DEFAULT_OPENAI_MODEL,
                 endpoint: str = OPENAI_CHAT_ENDPOINT, timeout: int = 300) -> None:
        if not api_key:
            raise OpenAIUnavailableError("OPENAI_API_KEY is not set.")
        self.model, self.endpoint, self.timeout = model, endpoint, timeout
        self.session = requests.Session()
        self.session.headers.update({"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"})

    def complete(self, messages: list[dict[str, str]], *, temperature: float = 0.2,
                 max_tokens: int = 1600) -> Completion:
        # Sampling parameters vary by model. Use the model's defaults.
        payload = {"model": self.model, "messages": messages, "max_completion_tokens": max_tokens}
        if self.model.startswith("gpt-6"):
            payload["reasoning_effort"] = "none"
        for attempt in range(2):
            try:
                response = self.session.post(self.endpoint, json=payload, timeout=self.timeout)
            except requests.RequestException as exc:
                raise OpenAIError("OpenAI request failed.") from exc
            code, error_type = _error_code(response) if not response.ok else ("", "")
            if code in {"credit_balance_exhausted", "insufficient_quota", "billing_hard_limit_reached"} or error_type == "insufficient_quota":
                raise OpenAIUnavailableError(f"OpenAI API quota or credits unavailable (HTTP {response.status_code}).")
            if response.status_code in (401, 403) or code == "invalid_api_key":
                raise OpenAIUnavailableError(f"OpenAI credentials or quota unavailable (HTTP {response.status_code}).")
            if response.status_code == 429 or response.status_code >= 500:
                if attempt == 0:
                    retry = response.headers.get("Retry-After", "")
                    time.sleep(min(10, max(1, int(retry))) if retry.isdigit() else 3)
                    continue
            if not response.ok:
                raise OpenAIError(f"OpenAI returned HTTP {response.status_code}.")
            try:
                data = response.json()
            except ValueError as exc:
                raise OpenAIError("OpenAI returned non-JSON data.") from exc
            if not isinstance(data, dict):
                raise OpenAIError("OpenAI returned an invalid response.")
            choices = data.get("choices") or []
            if choices and isinstance(choices[0], dict) and choices[0].get("finish_reason") == "length":
                raise OpenAIError("OpenAI response exceeded the output token budget.")
            text = _content_from_payload(data)
            if not text:
                raise OpenAIError("OpenAI returned no text.")
            model = data.get("model")
            return Completion(text=text, model=model if isinstance(model, str) and model else self.model)
        raise OpenAIError("OpenAI request failed after retrying.")
