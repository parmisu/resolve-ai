import pytest
from pydantic import TypeAdapter, ValidationError

from app.retrieval.schemas import (
    Citation,
    RetrievalQuery,
    RetrievalResult,
    RetrievalSuccess,
)


def citation_data():
    return {
        "document_id": "TF-SUB-001",
        "title": "TaskFlow Subscription Plans",
        "document_version": "1.0.0",
        "source_path": "data/knowledge_base/subscription-plans.md",
        "source_commit": "a" * 40,
        "document_sha256": "b" * 64,
        "section_path": ["TaskFlow Subscription Plans", "Available plans"],
        "section_anchor": "heading-0002",
        "chunk_id": "c" * 64,
        "chunk_sha256": "d" * 64,
        "body_char_start": 10,
        "body_char_end": 100,
        "ingestion_run_id": "00000000-0000-0000-0000-000000000001",
        "ingested_at": "2026-11-29T00:00:00Z",
    }


def test_query_trims_surrounding_whitespace():
    request = RetrievalQuery(query="  Which plans are available? \n")

    assert request.query == "Which plans are available?"
    assert request.top_k == 5


@pytest.mark.parametrize(
    "query",
    ["", " \n\t", "???", "🤍🤍", "a" * 2001, None, 123],
)
def test_invalid_queries_are_rejected(query):
    with pytest.raises(ValidationError):
        RetrievalQuery(query=query)


@pytest.mark.parametrize("top_k", [0, 11, True, "5"])
def test_invalid_result_limits_are_rejected(top_k):
    with pytest.raises(ValidationError):
        RetrievalQuery(query="Plans", top_k=top_k)


@pytest.mark.parametrize("score", [-1.1, 1.1, float("nan"), float("inf")])
def test_invalid_similarity_thresholds_are_rejected(score):
    with pytest.raises(ValidationError):
        RetrievalQuery(query="Plans", min_similarity=score)


def test_unknown_request_fields_are_rejected():
    with pytest.raises(ValidationError):
        RetrievalQuery(query="Plans", customer_id="unexpected")


def test_citation_url_uses_immutable_commit_without_internal_anchor():
    citation = Citation.model_validate(citation_data())

    assert citation.source_url == (
        "https://github.com/parmisu/resolve-ai/blob/"
        + "a" * 40
        + "/data/knowledge_base/subscription-plans.md"
    )
    assert "#" not in citation.source_url
    assert citation.model_dump()["source_url"] == citation.source_url


@pytest.mark.parametrize(
    "path",
    [
        "/tmp/policy.md",
        "data/knowledge_base/../secret.md",
        "data/knowledge_base/README.md",
        "data/knowledge_base//policy.md",
        "https://example.com/policy.md",
    ],
)
def test_invalid_citation_paths_are_rejected(path):
    data = citation_data()
    data["source_path"] = path

    with pytest.raises(ValidationError):
        Citation.model_validate(data)


def test_reversed_offsets_are_rejected():
    data = citation_data()
    data["body_char_end"] = data["body_char_start"]

    with pytest.raises(ValidationError):
        Citation.model_validate(data)


def test_naive_timestamp_is_rejected():
    data = citation_data()
    data["ingested_at"] = "2026-11-29T00:00:00"

    with pytest.raises(ValidationError):
        Citation.model_validate(data)


def test_success_requires_evidence():
    with pytest.raises(ValidationError):
        RetrievalSuccess(query="Plans", profile_id="a" * 64, hits=[])


def test_empty_and_unavailable_are_distinct_typed_outcomes():
    adapter = TypeAdapter(RetrievalResult)

    empty = adapter.validate_python(
        {
            "status": "empty",
            "query": "Plans",
            "profile_id": "a" * 64,
            "reason": "below_similarity_threshold",
        }
    )
    unavailable = adapter.validate_python(
        {
            "status": "unavailable",
            "query": "Plans",
            "reason": "database_unavailable",
        }
    )

    assert empty.status == "empty"
    assert unavailable.status == "unavailable"
    assert empty.hits == unavailable.hits == ()
