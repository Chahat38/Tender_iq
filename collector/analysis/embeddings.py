"""Embedding calls for the on-demand tender RAG path.

No SDK. Reuses the same provider key variables as the analysis and chat
stages. Without a key the pipeline still stores chunks and the chat path
falls back to BM25 only; it never fails the analysis because embeddings
are unavailable.
"""

from __future__ import annotations

import logging
import math
from typing import Any

from .providers import (
    GEMINI_URL,
    ProviderError,
    ProviderSettings,
    _post_with_retries,
    embedding_settings_from_env,
)

logger = logging.getLogger(__name__)

#: Chunks sent in one embedding request. Keeps request bodies bounded.
EMBED_BATCH_SIZE = 64

#: Per-chunk character cap for an embedding request.
EMBED_MAX_CHARS = 8_000


def _clamp(text: str, limit: int = EMBED_MAX_CHARS) -> str:
    value = (text or "").strip()
    return value if len(value) <= limit else value[:limit]


def cosine_similarity(left: list[float], right: list[float]) -> float:
    """Cosine similarity of two vectors; 0.0 for a bad or empty vector."""
    if not left or not right or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right, strict=False))
    left_norm = math.sqrt(sum(a * a for a in left))
    right_norm = math.sqrt(sum(b * b for b in right))
    if left_norm == 0 or right_norm == 0:
        return 0.0
    return dot / (left_norm * right_norm)


def embed_texts(
    texts: list[str],
    *,
    settings: ProviderSettings | None = None,
    transport: Any = None,
    task_type: str = "RETRIEVAL_DOCUMENT",
    timeout: float = 120.0,
    retry_attempts: int = 3,
) -> list[list[float]] | None:
    """Return one embedding per text, or None when no provider is set.

    ``transport`` exposes ``post(url, ...)``; tests inject a fake. The
    API key is sent in a header and is redacted from error messages.
    """
    cleaned = [_clamp(text) or " " for text in texts]
    if not cleaned:
        return []
    settings = settings or embedding_settings_from_env()
    if settings is None:
        return None
    if transport is None:
        import httpx as transport  # dependency of the API already

    vectors: list[list[float]] = []
    for start in range(0, len(cleaned), EMBED_BATCH_SIZE):
        batch = cleaned[start : start + EMBED_BATCH_SIZE]
        try:
            if settings.provider == "gemini":
                url = f"{GEMINI_URL}/{settings.model}:batchEmbedContents"
                response = _post_with_retries(
                    transport,
                    url,
                    api_key=settings.api_key,
                    attempts=retry_attempts,
                    headers={"x-goog-api-key": settings.api_key},
                    json={
                        "requests": [
                            {
                                "model": f"models/{settings.model}",
                                "content": {"parts": [{"text": text}]},
                                "taskType": task_type,
                            }
                            for text in batch
                        ]
                    },
                    timeout=timeout,
                )
            else:
                response = _post_with_retries(
                    transport,
                    f"{settings.base_url}/embeddings",
                    api_key=settings.api_key,
                    attempts=retry_attempts,
                    headers={"Authorization": f"Bearer {settings.api_key}"},
                    json={"model": settings.model, "input": batch},
                    timeout=timeout,
                )
            response.raise_for_status()
            body = response.json()
            if settings.provider == "gemini":
                items = body["embeddings"]
                batch_vectors = [
                    [float(value) for value in item["values"]] for item in items
                ]
            else:
                items = sorted(
                    body["data"], key=lambda item: item.get("index", 0)
                )
                batch_vectors = [
                    [float(value) for value in item["embedding"]]
                    for item in items
                ]
            if len(batch_vectors) != len(batch):
                raise ProviderError(
                    "embedding response count did not match the request"
                )
            vectors.extend(batch_vectors)
        except ProviderError:
            raise
        except Exception as exc:  # noqa: BLE001 - one provider error
            message = str(exc).replace(settings.api_key, "[REDACTED]")
            raise ProviderError(
                f"{type(exc).__name__}: {message}"[:400]
            ) from exc
    return vectors


def embed_query(
    text: str,
    *,
    settings: ProviderSettings | None = None,
    transport: Any = None,
) -> list[float] | None:
    """Embed one user question, or None when no provider is configured."""
    vectors = embed_texts(
        [text],
        settings=settings,
        transport=transport,
        task_type="RETRIEVAL_QUERY",
    )
    if not vectors:
        return None
    return vectors[0]
