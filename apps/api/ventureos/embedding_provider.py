"""The embedding contract shared by the API and catalog worker."""
import os
from math import hypot, isfinite
from struct import error as StructError, pack, unpack
from threading import Lock
from time import monotonic
from typing import Protocol

import httpx

DIMENSIONS = 1536


class EmbeddingUnavailable(Exception):
    """Semantic search cannot obtain a valid vector right now."""


class Embeddings(Protocol):
    model_key: str

    def embed(self, text: str) -> str: ...

    def close(self) -> None: ...


class GeminiEmbeddings:
    model_key = "gemini-embedding-2"

    def __init__(self, api_key: str, *, query: bool, transport: httpx.BaseTransport | None = None) -> None:
        self._prefix = "task: search result | query: " if query else "title: none | text: "
        self._client = httpx.Client(headers={"x-goog-api-key": api_key}, timeout=5, transport=transport)

    def embed(self, text: str) -> str:
        model = f"models/{self.model_key}"
        try:
            response = self._client.post(
                f"https://generativelanguage.googleapis.com/v1beta/{model}:embedContent",
                json={"model": model, "content": {"parts": [{"text": self._prefix + text}]},
                      "outputDimensionality": DIMENSIONS},
            )
            response.raise_for_status()
            values = response.json()["embedding"]["values"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            raise EmbeddingUnavailable("Gemini embedding unavailable") from None
        return encode_vector(values)

    def close(self) -> None:
        self._client.close()


def configured_embeddings(*, query: bool) -> Embeddings | None:
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    return CircuitEmbeddings(GeminiEmbeddings(key, query=query)) if key else None


class CircuitEmbeddings:
    """Stop sending requests after consecutive failures, then allow one probe."""

    def __init__(self, provider: Embeddings) -> None:
        self._provider = provider
        self.model_key = provider.model_key
        self._lock = Lock()
        self._failures = 0
        self._retry_at = None
        self._probing = False

    def embed(self, text: str) -> str:
        with self._lock:
            probe = self._retry_at is not None
            if probe:
                if self._probing or monotonic() < self._retry_at:
                    raise EmbeddingUnavailable("Embedding circuit open")
                self._probing = True

        available = False
        try:
            result = self._provider.embed(text)
            available = True
            return result
        finally:
            with self._lock:
                if probe:
                    self._probing = False
                if probe or self._retry_at is None:
                    self._failures = 0 if available else self._failures + 1
                    self._retry_at = monotonic() + 30 if self._failures >= 3 else None

    def close(self) -> None:
        self._provider.close()


def encode_vector(raw: object) -> str:
    """Validate the provider's result and encode a pgvector bind value."""
    if not isinstance(raw, list) or len(raw) != DIMENSIONS:
        raise EmbeddingUnavailable("Unexpected embedding dimension")
    values = []
    for value in raw:
        if type(value) not in (int, float):
            raise EmbeddingUnavailable("Invalid embedding component")
        try:
            component, = unpack("f", pack("f", value))
        except (OverflowError, ValueError, StructError) as exc:
            raise EmbeddingUnavailable("Invalid embedding component") from exc
        if not isfinite(component):
            raise EmbeddingUnavailable("Invalid embedding component")
        values.append(component)
    length = hypot(*values)
    if not length:
        raise EmbeddingUnavailable("Empty embedding vector")
    return "[" + ",".join(str(value / length) for value in values) + "]"
