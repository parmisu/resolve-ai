"""Validated Ollama embeddings for TaskFlow retrieval."""

import hashlib
import json
import math
import re
from dataclasses import dataclass

import httpx

MODEL_NAME = "nomic-embed-text:v1.5"
DIMENSIONS = 768
DOCUMENT_PREFIX = "search_document: "
QUERY_PREFIX = "search_query: "


class EmbeddingError(RuntimeError):
    """Embedding generation or model verification failed."""


@dataclass(frozen=True)
class EmbeddingProfile:
    model_name: str
    model_digest: str

    @property
    def profile_id(self) -> str:
        recipe = {
            "provider": "ollama",
            "model_name": self.model_name,
            "model_digest": self.model_digest,
            "dimensions": DIMENSIONS,
            "document_prefix": DOCUMENT_PREFIX,
            "query_prefix": QUERY_PREFIX,
            "normalization": "l2-v1",
            "truncate": False,
        }
        encoded = json.dumps(recipe, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
        return hashlib.sha256(encoded).hexdigest()


def document_input_sha256(text: str) -> str:
    """Hash exactly the text sent to the document embedding endpoint."""
    return hashlib.sha256((DOCUMENT_PREFIX + text).encode("utf-8")).hexdigest()


def validate_vector(value: object) -> list[float]:
    """Require a finite, nonzero 768-dimensional vector and normalize it."""
    if not isinstance(value, list) or len(value) != DIMENSIONS:
        raise EmbeddingError(f"Expected a {DIMENSIONS}-dimensional vector.")

    numbers = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise EmbeddingError("Vector contains a nonnumeric value.")
        try:
            number = float(item)
        except (ValueError, OverflowError) as exc:
            raise EmbeddingError("Vector contains an invalid number.") from exc
        if not math.isfinite(number):
            raise EmbeddingError("Vector contains a nonfinite value.")
        numbers.append(number)

    norm = math.hypot(*numbers)
    if not math.isfinite(norm) or norm == 0:
        raise EmbeddingError("Vector has an invalid magnitude.")

    return [number / norm for number in numbers]


class OllamaEmbedder:
    """Use an injected HTTP client; its caller owns its lifetime."""

    def __init__(self, client: httpx.Client) -> None:
        self.client = client
        self.profile = EmbeddingProfile(
            model_name=MODEL_NAME,
            model_digest=self._model_digest(),
        )

    def _request(self, method: str, path: str, **kwargs) -> dict:
        try:
            response = self.client.request(method, path, timeout=120.0, **kwargs)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise EmbeddingError("Ollama request failed.") from exc

        try:
            payload = response.json()
        except ValueError as exc:
            raise EmbeddingError("Ollama returned invalid JSON.") from exc

        if not isinstance(payload, dict) or "error" in payload:
            raise EmbeddingError("Ollama returned an invalid response.")
        return payload

    def _model_digest(self) -> str:
        payload = self._request("GET", "/api/tags")
        models = payload.get("models")
        if not isinstance(models, list):
            raise EmbeddingError("Ollama returned an invalid model list.")

        matches = [
            model
            for model in models
            if isinstance(model, dict) and model.get("name") == MODEL_NAME
        ]
        if len(matches) != 1:
            raise EmbeddingError(f"Expected installed model {MODEL_NAME}.")

        digest = matches[0].get("digest")
        if not isinstance(digest, str):
            raise EmbeddingError("Model digest is missing.")
        digest = digest.removeprefix("sha256:")
        if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise EmbeddingError("Model digest is invalid.")
        return digest

    def verify_model(self) -> None:
        if self._model_digest() != self.profile.model_digest:
            raise EmbeddingError("Model changed; restart embedding indexing.")

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._embed(texts, DOCUMENT_PREFIX)

    def embed_query(self, text: str) -> list[float]:
        return self._embed([text], QUERY_PREFIX)[0]

    def _embed(self, texts: list[str], prefix: str) -> list[list[float]]:
        if not isinstance(texts, list):
            raise EmbeddingError("Expected a list of texts.")
        if not texts:
            return []
        if any(not isinstance(text, str) or not text.strip() for text in texts):
            raise EmbeddingError("Embedding input must contain nonblank text.")

        self.verify_model()
        payload = self._request(
            "POST",
            "/api/embed",
            json={
                "model": self.profile.model_name,
                "input": [prefix + text for text in texts],
                "truncate": False,
            },
        )

        if payload.get("model") != self.profile.model_name:
            raise EmbeddingError("Ollama returned an unexpected model.")

        vectors = payload.get("embeddings")
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            raise EmbeddingError("Embedding count does not match input count.")

        validated = [validate_vector(vector) for vector in vectors]
        self.verify_model()
        return validated
