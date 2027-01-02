"""Shared exceptions."""

import re


class VerdictError(RuntimeError):
    """Base error raised by Verdict Research."""


class OxylabsError(VerdictError):
    """Oxylabs request failed or returned unusable data."""


class LLMError(VerdictError):
    """An AI provider failed. ``fatal`` means retrying is pointless for this run."""

    fatal = False


class ProvidersUnavailableError(LLMError):
    """All configured providers have permanent failures for this run."""

    fatal = True


def describe_llm_failure(error: Exception) -> str:
    """Return operational detail without exposing provider responses or credentials."""
    text = str(error).lower()
    codes = sorted(set(re.findall(r"\b(?:400|401|403|404|408|410|413|422|429|500|502|503|504)\b", text)))
    reasons = (("quota", "quota unavailable"), ("credits", "credits unavailable"),
               ("credentials", "credentials unavailable"), ("key", "credentials unavailable"),
               ("timed out", "request timed out"), ("timeout", "request timed out"),
               ("rate limit", "rate limited"), ("end of life", "model retired"),
               ("no text", "empty response"), ("non-json", "invalid response"))
    labels = list(dict.fromkeys(label for marker, label in reasons if marker in text))
    providers = [name for name in ("OpenAI", "NVIDIA", "Gemini", "OpenRouter") if name.lower() in text]
    detail = ", ".join([*(f"HTTP {code}" for code in codes), *labels]) or "provider request failed"
    return f"{'/'.join(providers)}: {detail}" if providers else detail


class OpenRouterError(LLMError):
    """OpenRouter request failed on every configured model."""


class NvidiaError(LLMError):
    """NVIDIA NIM request failed on every configured model."""


class OpenAIError(LLMError):
    """An OpenAI API request failed."""


class GeminiError(LLMError):
    """Gemini request failed on every configured model."""


class ExtractionError(VerdictError):
    """A page could not be reduced to readable text."""
