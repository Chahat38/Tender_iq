"""LLM access for the analysis and chat stages.

Plain HTTP, no SDK. Two providers, chosen from the environment:

* ``gemini`` - ``GEMINI_API_KEY`` (``TENDERSCOUT_ANALYSIS_MODEL`` overrides
  the model name);
* ``openai`` - any OpenAI-compatible endpoint via ``OPENAI_API_KEY`` and
  optional ``OPENAI_BASE_URL`` / ``TENDERSCOUT_LLM_MODEL``, the same
  variables ``ai.py`` already uses.

Nothing here may browse or call a tool: the model gets text and must
answer with JSON. A missing key is not an error; the pipeline falls back
to its deterministic reading and says so.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"
DEFAULT_GEMINI_EMBEDDING_MODEL = "gemini-embedding-001"
DEFAULT_OPENAI_EMBEDDING_MODEL = "text-embedding-3-small"

#: Text the model sees per request; keeps prompts bounded and cheap.
#: Large tenders can have long PDFs and multiple attachments, so the
#: default covers very large tender packs; override per request with
#: max_chars or TENDERSCOUT_ANALYSIS_MAX_PROMPT_CHARS for smaller models.
MAX_PROMPT_CHARS = 1_000_000


class ProviderError(RuntimeError):
    """The provider call failed; the pipeline reports and degrades."""


@dataclass(frozen=True)
class ProviderSettings:
    """Who answers, and how."""

    provider: str  # "gemini" | "openai"
    model: str
    api_key: str
    base_url: str | None = None


@dataclass
class LLMAnswer:
    """One JSON answer plus what it cost."""

    data: dict[str, Any]
    provider: str
    model: str
    duration_ms: int
    tokens: int | None = None


def settings_from_env() -> ProviderSettings | None:
    """Provider settings from the environment, or None when unconfigured."""
    gemini_key = os.environ.get("GEMINI_API_KEY")
    if gemini_key:
        return ProviderSettings(
            "gemini",
            os.environ.get("TENDERSCOUT_ANALYSIS_MODEL", DEFAULT_GEMINI_MODEL),
            gemini_key,
        )
    openai_key = os.environ.get("OPENAI_API_KEY")
    if openai_key:
        return ProviderSettings(
            "openai",
            os.environ.get("TENDERSCOUT_LLM_MODEL", DEFAULT_OPENAI_MODEL),
            openai_key,
            os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip(
                "/"
            ),
        )
    return None


def embedding_settings_from_env() -> ProviderSettings | None:
    """Embedding provider settings from the same key variables as chat."""
    gemini_key = os.environ.get("GEMINI_API_KEY")
    if gemini_key:
        return ProviderSettings(
            "gemini",
            os.environ.get(
                "TENDERSCOUT_EMBEDDING_MODEL", DEFAULT_GEMINI_EMBEDDING_MODEL
            ),
            gemini_key,
        )
    openai_key = os.environ.get("OPENAI_API_KEY")
    if openai_key:
        return ProviderSettings(
            "openai",
            os.environ.get(
                "TENDERSCOUT_EMBEDDING_MODEL", DEFAULT_OPENAI_EMBEDDING_MODEL
            ),
            openai_key,
            os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip(
                "/"
            ),
        )
    return None


def _clamp(text: str, limit: int = MAX_PROMPT_CHARS) -> str:
    return text if len(text) <= limit else text[:limit]


def _extract_json(content: str) -> dict[str, Any]:
    """Parse the model's JSON, tolerating a fenced code block."""
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ProviderError("the model did not return a JSON object")
    try:
        data = json.loads(text[start : end + 1])
    except ValueError as exc:
        raise ProviderError(f"the model returned invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ProviderError("the model returned JSON that is not an object")
    return data


def ask_json(
    system_prompt: str,
    user_text: str,
    *,
    settings: ProviderSettings | None = None,
    transport: Any = None,
    timeout: float = 120.0,
    max_chars: int = MAX_PROMPT_CHARS,
) -> LLMAnswer:
    """One JSON-only turn with the configured provider.

    ``transport`` exposes ``post(url, ...)`` (httpx or requests); tests
    inject a fake. The key never appears in logs or error messages.
    """
    settings = settings or settings_from_env()
    if settings is None:
        raise ProviderError("no analysis provider is configured")
    if transport is None:
        import httpx as transport  # dependency of the API already

    started = time.monotonic()
    try:
        if settings.provider == "gemini":
            url = f"{GEMINI_URL}/{settings.model}:generateContent"
            response = transport.post(
                url,
                headers={"x-goog-api-key": settings.api_key},
                json={
                    "systemInstruction": {"parts": [{"text": system_prompt}]},
                    "contents": [
                        {"role": "user", "parts": [{"text": _clamp(user_text, max_chars)}]}
                    ],
                    "generationConfig": {
                        "temperature": 0,
                        "responseMimeType": "application/json",
                    },
                },
                timeout=timeout,
            )
        else:
            response = transport.post(
                f"{settings.base_url}/chat/completions",
                json={
                    "model": settings.model,
                    "temperature": 0,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": _clamp(user_text, max_chars)},
                    ],
                },
                headers={"Authorization": f"Bearer {settings.api_key}"},
                timeout=timeout,
            )
        response.raise_for_status()
        body = response.json()
    except ProviderError:
        raise
    except Exception as exc:  # noqa: BLE001 - any transport failure is one error
        # httpx includes the URL in its message. Remove the key even if a
        # future transport or proxy echoes it back.
        message = str(exc).replace(settings.api_key, "[REDACTED]")
        raise ProviderError(f"{type(exc).__name__}: {message}"[:400]) from exc

    try:
        if settings.provider == "gemini":
            parts = body["candidates"][0]["content"]["parts"]
            content = "".join(part.get("text", "") for part in parts)
            usage = body.get("usageMetadata") or {}
            tokens = usage.get("totalTokenCount")
        else:
            content = body["choices"][0]["message"]["content"]
            tokens = (body.get("usage") or {}).get("total_tokens")
    except (KeyError, IndexError, TypeError) as exc:
        raise ProviderError(f"unexpected provider response: {exc}") from exc

    return LLMAnswer(
        data=_extract_json(content),
        provider=settings.provider,
        model=settings.model,
        duration_ms=int((time.monotonic() - started) * 1000),
        tokens=tokens if isinstance(tokens, int) else None,
    )
