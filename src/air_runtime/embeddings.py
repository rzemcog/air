"""Ollama /api/embed client and pure-Python vector math using stdlib only."""

from __future__ import annotations

import array
import json
import math
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Sequence


class EmbeddingUnavailableError(RuntimeError):
    """Raised when the embedding service is unreachable, times out, or returns invalid data."""


@dataclass(frozen=True)
class EmbedResult:
    """Normalized embedding vectors returned by OllamaEmbedClient."""

    vectors: list[list[float]]
    model_id: str
    dim: int


def normalize_vector(vec: Sequence[float]) -> list[float]:
    """L2-normalize a float vector. Raises EmbeddingUnavailableError on zero-norm or non-finite values."""
    if not vec:
        raise EmbeddingUnavailableError("Received empty embedding vector")
    floats: list[float] = []
    sq_sum = 0.0
    for val in vec:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise EmbeddingUnavailableError(f"Non-numeric element in embedding vector: {val!r}")
        fval = float(val)
        if not math.isfinite(fval):
            raise EmbeddingUnavailableError(f"Non-finite element in embedding vector: {fval!r}")
        floats.append(fval)
        sq_sum += fval * fval

    norm = math.sqrt(sq_sum)
    if norm <= 0.0 or not math.isfinite(norm):
        raise EmbeddingUnavailableError("Zero-norm embedding vector cannot be normalized")
    return [x / norm for x in floats]


def pack_vector(vec: Sequence[float]) -> bytes:
    """Pack a float vector into a compact float32 binary BLOB via array('f')."""
    return array.array("f", vec).tobytes()


def unpack_vector(blob: bytes) -> array.array[float]:
    """Unpack a float32 binary BLOB into an array('f')."""
    if len(blob) % 4 != 0:
        raise ValueError(f"Corrupt vector blob length {len(blob)}: not a multiple of 4")
    arr = array.array("f")
    arr.frombytes(blob)
    return arr


def cosine_similarity(a: Sequence[float] | array.array[float], b: Sequence[float] | array.array[float]) -> float:
    """Compute cosine similarity between two vectors in pure Python."""
    if len(a) != len(b) or not a:
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for x, y in zip(a, b):
        dot += x * y
        norm_a += x * x
        norm_b += y * y
    denom = math.sqrt(norm_a) * math.sqrt(norm_b)
    if denom <= 0.0:
        return 0.0
    sim = dot / denom
    if sim > 1.0:
        return 1.0
    if sim < -1.0:
        return -1.0
    return sim


class OllamaEmbedClient:
    """HTTP client for Ollama's /api/embed endpoint using urllib.request."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:11434",
        model: str = "bge-m3:latest",
        timeout_sec: float = 5.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_sec = float(timeout_sec)

    def health_check(self) -> bool:
        """Return True if Ollama server responds with HTTP 200 on /api/tags."""
        url = f"{self.base_url}/api/tags"
        req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                return 200 <= resp.status < 300
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError):
            return False

    def embed(self, texts: str | Sequence[str]) -> EmbedResult:
        """Embed a single string or sequence of strings via POST /api/embed.

        Returns normalized float vectors and model_id. Never fabricates zero vectors.
        """
        if isinstance(texts, str):
            inputs: list[str] = [texts]
            payload_input: str | list[str] = texts
        else:
            inputs = list(texts)
            if not inputs:
                return EmbedResult(vectors=[], model_id=self.model, dim=0)
            payload_input = inputs

        url = f"{self.base_url}/api/embed"
        body = json.dumps({"model": self.model, "input": payload_input}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                status = resp.status
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            raise EmbeddingUnavailableError(
                f"Ollama /api/embed HTTP {exc.code}: {detail or exc.reason}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise EmbeddingUnavailableError(
                f"Ollama /api/embed unreachable at {url}: {exc}"
            ) from exc

        if status < 200 or status >= 300:
            raise EmbeddingUnavailableError(f"Ollama /api/embed returned status {status}")

        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise EmbeddingUnavailableError(f"Invalid JSON from Ollama /api/embed: {exc}") from exc

        if not isinstance(data, dict):
            raise EmbeddingUnavailableError("Unexpected non-object response from Ollama /api/embed")

        raw_embeddings = data.get("embeddings")
        if raw_embeddings is None and isinstance(data.get("embedding"), list):
            raw_embeddings = [data["embedding"]]

        if not isinstance(raw_embeddings, list) or len(raw_embeddings) != len(inputs):
            raise EmbeddingUnavailableError(
                f"Invalid embeddings shape: expected {len(inputs)} vectors, "
                f"got {len(raw_embeddings) if isinstance(raw_embeddings, list) else type(raw_embeddings).__name__}"
            )

        normalized: list[list[float]] = []
        expected_dim: int | None = None
        for idx, raw_vec in enumerate(raw_embeddings):
            if not isinstance(raw_vec, list):
                raise EmbeddingUnavailableError(f"Embedding at index {idx} is not a list")
            vec = normalize_vector(raw_vec)
            if expected_dim is None:
                expected_dim = len(vec)
            elif len(vec) != expected_dim:
                raise EmbeddingUnavailableError(
                    f"Inconsistent embedding dimensions: expected {expected_dim}, got {len(vec)} at index {idx}"
                )
            normalized.append(vec)

        model_id = str(data.get("model") or self.model)
        return EmbedResult(
            vectors=normalized,
            model_id=model_id,
            dim=expected_dim or 0,
        )
