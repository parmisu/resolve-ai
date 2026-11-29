import hashlib
import json
import math

import httpx
import pytest

from app.retrieval.embeddings import (
    DIMENSIONS,
    DOCUMENT_PREFIX,
    MODEL_NAME,
    QUERY_PREFIX,
    EmbeddingError,
    EmbeddingProfile,
    OllamaEmbedder,
    document_input_sha256,
    validate_vector,
)

DIGEST = "a" * 64


def model_response(digest=DIGEST):
    return httpx.Response(
        200,
        json={"models": [{"name": MODEL_NAME, "digest": digest}]},
    )


def test_profile_is_deterministic_and_tracks_model_revision():
    first = EmbeddingProfile(MODEL_NAME, DIGEST)
    same = EmbeddingProfile(MODEL_NAME, DIGEST)
    changed = EmbeddingProfile(MODEL_NAME, "b" * 64)

    assert first.profile_id == same.profile_id
    assert len(first.profile_id) == 64
    assert first.profile_id != changed.profile_id


def test_input_hash_includes_document_prefix():
    text = "TaskFlow plans."
    expected = hashlib.sha256((DOCUMENT_PREFIX + text).encode("utf-8")).hexdigest()

    assert document_input_sha256(text) == expected


def test_document_and_query_requests_use_correct_prefixes():
    requests = []

    def handler(request):
        if request.url.path == "/api/tags":
            return model_response()

        payload = json.loads(request.content)
        requests.append(payload)
        return httpx.Response(
            200,
            json={
                "model": MODEL_NAME,
                "embeddings": [[1.0] * DIMENSIONS for _ in payload["input"]],
            },
        )

    with httpx.Client(
        base_url="http://ollama.test",
        transport=httpx.MockTransport(handler),
    ) as client:
        embedder = OllamaEmbedder(client)
        documents = embedder.embed_documents(["First document", "Second"])
        query = embedder.embed_query("Which plan?")

    assert requests[0]["input"] == [
        DOCUMENT_PREFIX + "First document",
        DOCUMENT_PREFIX + "Second",
    ]
    assert requests[1]["input"] == [QUERY_PREFIX + "Which plan?"]
    assert all(payload["truncate"] is False for payload in requests)
    assert len(documents) == 2
    assert len(query) == DIMENSIONS
    assert math.hypot(*query) == pytest.approx(1.0)


@pytest.mark.parametrize(
    "vector",
    [
        [],
        [1.0] * (DIMENSIONS - 1),
        [0.0] * DIMENSIONS,
        [True] + [1.0] * (DIMENSIONS - 1),
        ["1"] + [1.0] * (DIMENSIONS - 1),
        [float("nan")] + [1.0] * (DIMENSIONS - 1),
        [float("inf")] + [1.0] * (DIMENSIONS - 1),
    ],
)
def test_invalid_vectors_are_rejected(vector):
    with pytest.raises(EmbeddingError):
        validate_vector(vector)


def test_blank_input_is_rejected_without_embedding_request():
    def handler(request):
        assert request.url.path == "/api/tags"
        return model_response()

    with httpx.Client(
        base_url="http://ollama.test",
        transport=httpx.MockTransport(handler),
    ) as client:
        embedder = OllamaEmbedder(client)
        assert embedder.embed_documents([]) == []
        with pytest.raises(EmbeddingError, match="nonblank"):
            embedder.embed_documents([" "])


def test_embedding_count_must_match_inputs():
    def handler(request):
        if request.url.path == "/api/tags":
            return model_response()
        return httpx.Response(200, json={"model": MODEL_NAME, "embeddings": []})

    with httpx.Client(
        base_url="http://ollama.test",
        transport=httpx.MockTransport(handler),
    ) as client:
        embedder = OllamaEmbedder(client)
        with pytest.raises(EmbeddingError, match="count"):
            embedder.embed_documents(["A document"])


def test_model_change_during_embedding_is_rejected():
    tag_calls = 0

    def handler(request):
        nonlocal tag_calls
        if request.url.path == "/api/tags":
            tag_calls += 1
            digest = DIGEST if tag_calls < 3 else "b" * 64
            return model_response(digest)
        return httpx.Response(
            200,
            json={
                "model": MODEL_NAME,
                "embeddings": [[1.0] * DIMENSIONS],
            },
        )

    with httpx.Client(
        base_url="http://ollama.test",
        transport=httpx.MockTransport(handler),
    ) as client:
        embedder = OllamaEmbedder(client)
        with pytest.raises(EmbeddingError, match="Model changed"):
            embedder.embed_documents(["A document"])


@pytest.mark.parametrize("failure", ["timeout", "http", "json"])
def test_ollama_failures_raise_embedding_error(failure):
    def handler(request):
        if request.url.path == "/api/tags":
            return model_response()
        if failure == "timeout":
            raise httpx.ReadTimeout("Timed out", request=request)
        if failure == "http":
            return httpx.Response(500, json={"error": "Failed"})
        return httpx.Response(200, text="not-json")

    with httpx.Client(
        base_url="http://ollama.test",
        transport=httpx.MockTransport(handler),
    ) as client:
        embedder = OllamaEmbedder(client)
        with pytest.raises(EmbeddingError):
            embedder.embed_documents(["A document"])
