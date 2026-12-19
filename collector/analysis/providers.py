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


_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})


def _retryable_exception(exc: Exception) -> bool:
    name = type(exc).__name__.lower()
    return "timeout" in name or "ratelimit" in name or "rate_limit" in name


def _post_with_retries(
    transport: Any,
    url: str,
    *,
    api_key: str,
    attempts: int = 3,
    **kwargs: Any,
) -> Any:
    """Post with bounded backoff for rate limits and transient failures."""
    last_error: Exception | None = None
    for attempt in range(max(1, attempts)):
        try:
            response = transport.post(url, **kwargs)
        except Exception as exc:  # noqa: BLE001 - redact, then decide
            last_error = exc
            if attempt + 1 >= attempts or not _retryable_exception(exc):
                message = str(exc).replace(api_key, "[REDACTED]")
                raise ProviderError(f"{type(exc).__name__}: {message}"[:400]) from exc
            time.sleep(0.25 * (2**attempt))
            continue
        status = int(getattr(response, "status_code", 0) or 0)
        if status in _RETRYABLE_STATUSES and attempt + 1 < attempts:
            time.sleep(0.25 * (2**attempt))
            continue
        return response
    if last_error is not None:  # pragma: no cover - loop always returns or raises
        raise ProviderError(str(last_error)[:400])
    raise ProviderError("the provider request failed")


def ask_json(
    system_prompt: str,
    user_text: str,
    *,
    settings: ProviderSettings | None = None,
    transport: Any = None,
    timeout: float = 120.0,
    max_chars: int = MAX_PROMPT_CHARS,
    retry_attempts: int = 3,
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
            response = _post_with_retries(
                transport,
                url,
                api_key=settings.api_key,
                attempts=retry_attempts,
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
            response = _post_with_retries(
                transport,
                f"{settings.base_url}/chat/completions",
                api_key=settings.api_key,
                attempts=retry_attempts,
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


@dataclass(frozen=True)
class ToolCall:
    """One function the model asks the research agent to execute."""

    name: str
    arguments: dict[str, Any]
    id: str = ""


@dataclass
class ToolAnswer:
    """A tool-calling turn: zero or more calls, and an optional final JSON."""

    tool_calls: list[ToolCall]
    final: dict[str, Any] | None
    provider: str
    model: str
    duration_ms: int
    tokens: int | None = None


@dataclass(frozen=True)
class ToolExchange:
    """Calls from one model turn paired with the real results they produced."""

    calls: list[ToolCall]
    results: list[dict[str, Any]]


def _tool_call_id(call: ToolCall, exchange_index: int, call_index: int) -> str:
    return call.id or f"call_{exchange_index + 1}_{call_index + 1}"


def _tool_result_json(result: dict[str, Any]) -> str:
    """Bounded, JSON-safe text for provider function response messages."""
    try:
        raw = json.dumps(result, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        raw = str(result)
    return raw[:20_000]


def _tool_arguments(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw or "{}")
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def ask_tools(
    system_prompt: str,
    user_text: str,
    tools: list[dict[str, Any]],
    *,
    settings: ProviderSettings | None = None,
    transport: Any = None,
    timeout: float = 120.0,
    max_chars: int = MAX_PROMPT_CHARS,
    retry_attempts: int = 3,
    exchanges: list[ToolExchange] | None = None,
) -> ToolAnswer:
    """One controlled tool-calling turn with Gemini or an OpenAI-compatible model.

    ``exchanges`` carries earlier calls and their real results back into the
    conversation, so the model reasons from tool output instead of a Python
    summary. The model never browses itself: it can only name a tool from
    ``tools``, and the agent executes that tool against fetched evidence.
    """
    settings = settings or settings_from_env()
    if settings is None:
        raise ProviderError("no analysis provider is configured")
    if transport is None:
        import httpx as transport  # dependency of the API already

    exchanges = list(exchanges or [])
    gemini_contents: list[dict[str, Any]] = [
        {"role": "user", "parts": [{"text": _clamp(user_text, max_chars)}]}
    ]
    openai_messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": _clamp(user_text, max_chars)},
    ]
    for exchange_index, exchange in enumerate(exchanges):
        calls = list(exchange.calls)
        results = list(exchange.results)
        model_parts = [
            {"functionCall": {"name": call.name, "args": call.arguments}}
            for call in calls
        ]
        if model_parts:
            gemini_contents.append({"role": "model", "parts": model_parts})
        response_parts: list[dict[str, Any]] = []
        for call_index, call in enumerate(calls):
            result = results[call_index] if call_index < len(results) else {}
            name = (
                result.get("name")
                if isinstance(result, dict) and result.get("name")
                else call.name
            )
            response_parts.append(
                {
                    "functionResponse": {
                        "name": str(name),
                        "response": {"result": _tool_result_json(result)},
                    }
                }
            )
        if response_parts:
            gemini_contents.append({"role": "user", "parts": response_parts})

        openai_messages.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": _tool_call_id(call, exchange_index, call_index),
                        "type": "function",
                        "function": {
                            "name": call.name,
                            "arguments": _tool_result_json(call.arguments),
                        },
                    }
                    for call_index, call in enumerate(calls)
                ],
            }
        )
        for call_index, call in enumerate(calls):
            result = results[call_index] if call_index < len(results) else {}
            openai_messages.append(
                {
                    "role": "tool",
                    "tool_call_id": _tool_call_id(call, exchange_index, call_index),
                    "content": _tool_result_json(result),
                }
            )

    started = time.monotonic()
    try:
        if settings.provider == "gemini":
            payload: dict[str, Any] = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": gemini_contents,
                "tools": [{"functionDeclarations": tools}],
                "toolConfig": {
                    "functionCallingConfig": {"mode": "AUTO"}
                },
                "generationConfig": {"temperature": 0},
            }
            response = _post_with_retries(
                transport,
                f"{GEMINI_URL}/{settings.model}:generateContent",
                api_key=settings.api_key,
                attempts=retry_attempts,
                headers={"x-goog-api-key": settings.api_key},
                json=payload,
                timeout=timeout,
            )
        else:
            response = _post_with_retries(
                transport,
                f"{settings.base_url}/chat/completions",
                api_key=settings.api_key,
                attempts=retry_attempts,
                json={
                    "model": settings.model,
                    "temperature": 0,
                    "tools": [
                        {
                            "type": "function",
                            "function": {
                                "name": tool["name"],
                                "description": tool.get("description", ""),
                                "parameters": tool.get("parameters", {}),
                            },
                        }
                        for tool in tools
                    ],
                    "tool_choice": "auto",
                    "messages": openai_messages,
                },
                headers={"Authorization": f"Bearer {settings.api_key}"},
                timeout=timeout,
            )
        response.raise_for_status()
        body = response.json()
    except ProviderError:
        raise
    except Exception as exc:  # noqa: BLE001 - hide keys in every error path
        message = str(exc).replace(settings.api_key, "[REDACTED]")
        raise ProviderError(f"{type(exc).__name__}: {message}"[:400]) from exc

    calls: list[ToolCall] = []
    final: dict[str, Any] | None = None
    try:
        if settings.provider == "gemini":
            parts = body["candidates"][0]["content"]["parts"]
            usage = body.get("usageMetadata") or {}
            tokens = usage.get("totalTokenCount")
            text_parts: list[str] = []
            for part in parts:
                function = part.get("functionCall")
                if function:
                    calls.append(
                        ToolCall(
                            str(function.get("name") or ""),
                            _tool_arguments(function.get("args")),
                        )
                    )
                elif part.get("text"):
                    text_parts.append(str(part["text"]))
            if text_parts:
                try:
                    final = _extract_json("".join(text_parts))
                except ProviderError:
                    final = None
        else:
            message = body["choices"][0]["message"]
            tokens = (body.get("usage") or {}).get("total_tokens")
            for item in message.get("tool_calls") or []:
                function = item.get("function") or {}
                calls.append(
                    ToolCall(
                        str(function.get("name") or ""),
                        _tool_arguments(function.get("arguments")),
                        str(item.get("id") or ""),
                    )
                )
            content = str(message.get("content") or "").strip()
            if content:
                try:
                    final = _extract_json(content)
                except ProviderError:
                    final = None
    except (KeyError, IndexError, TypeError) as exc:
        raise ProviderError(f"unexpected provider response: {exc}") from exc

    return ToolAnswer(
        tool_calls=[call for call in calls if call.name],
        final=final,
        provider=settings.provider,
        model=settings.model,
        duration_ms=int((time.monotonic() - started) * 1000),
        tokens=tokens if isinstance(tokens, int) else None,
    )
