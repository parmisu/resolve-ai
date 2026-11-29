import hashlib
import json

import httpx
import pytest

from app.retrieval.evidence import (
    EVIDENCE_MODEL,
    EvidenceError,
    OllamaEvidenceAssessor,
)
from app.retrieval.schemas import Citation, RetrievalHit, RetrievalSuccess

TEXT = (
    "## Available plans\n"
    "\n"
    "| Plan | Monthly price |\n"
    "|---|---|\n"
    "| Team | $39 |\n"
    "\n"
    "Prices are per workspace, excluding applicable taxes.\n"
)
CHUNK_ID = "c" * 64


@pytest.fixture
def retrieval():
    citation = Citation(
        document_id="TF-SUB-001",
        title="TaskFlow Subscription Plans",
        document_version="1.0.0",
        source_path="data/knowledge_base/subscription-plans.md",
        source_commit="a" * 40,
        document_sha256="b" * 64,
        section_path=("TaskFlow Subscription Plans", "Available plans"),
        section_anchor="heading-0002",
        chunk_id=CHUNK_ID,
        chunk_sha256=hashlib.sha256(TEXT.encode()).hexdigest(),
        body_char_start=0,
        body_char_end=len(TEXT),
        ingestion_run_id="00000000-0000-0000-0000-000000000001",
        ingested_at="2026-11-29T00:00:00Z",
    )
    return RetrievalSuccess(
        query="How much does the Team plan cost?",
        profile_id="d" * 64,
        hits=(
            RetrievalHit(
                text=TEXT,
                similarity=0.8,
                citation=citation,
            ),
        ),
    )


def span(chunk_id=CHUNK_ID, start=3, end=7):
    return {
        "chunk_id": chunk_id,
        "start_line": start,
        "end_line": end,
    }


def model_response(selection, *, done_reason="stop"):
    return httpx.Response(
        200,
        json={
            "model": EVIDENCE_MODEL,
            "done": True,
            "done_reason": done_reason,
            "message": {
                "role": "assistant",
                "content": json.dumps(selection),
            },
        },
    )


def run_assessor(retrieval, handler):
    with httpx.Client(
        base_url="http://ollama.test",
        transport=httpx.MockTransport(handler),
    ) as client:
        return OllamaEvidenceAssessor(client).assess(retrieval)


def test_selected_source_preserves_complete_section(retrieval):
    def handler(request):
        payload = json.loads(request.content)
        assert payload["model"] == EVIDENCE_MODEL
        assert payload["stream"] is False
        assert "spans" in payload["format"]["properties"]

        supplied = json.loads(payload["messages"][1]["content"])
        lines = supplied["evidence"][0]["lines"]
        assert lines[0]["number"] == 1
        assert "".join(line["text"] for line in lines) == TEXT

        return model_response({"verdict": "supported", "spans": [span()]})

    result = run_assessor(retrieval, handler)

    assert result.verdict == "supported"
    assert result.evidence[0].quote == TEXT


@pytest.mark.parametrize(
    "selected_span",
    [
        span(chunk_id="f" * 64),
        span(end=100),
        span(start=0),
        span(start=5, end=3),
        span(start=2, end=2),
    ],
)
def test_invalid_or_blank_spans_are_rejected(retrieval, selected_span):
    with pytest.raises(EvidenceError):
        run_assessor(
            retrieval,
            lambda request: model_response(
                {"verdict": "supported", "spans": [selected_span]}
            ),
        )


@pytest.mark.parametrize(
    "verdict",
    ["unsupported", "account_lookup_required"],
)
def test_non_supported_assessment_is_preserved(retrieval, verdict):
    result = run_assessor(
        retrieval,
        lambda request: model_response({"verdict": verdict, "spans": []}),
    )
    assert result.verdict == verdict
    assert result.evidence == ()


def test_truncated_generation_is_rejected(retrieval):
    with pytest.raises(EvidenceError, match="incomplete"):
        run_assessor(
            retrieval,
            lambda request: model_response(
                {"verdict": "unsupported", "spans": []},
                done_reason="length",
            ),
        )


def test_supported_without_spans_is_rejected(retrieval):
    with pytest.raises(EvidenceError, match="schema"):
        run_assessor(
            retrieval,
            lambda request: model_response({"verdict": "supported", "spans": []}),
        )


@pytest.mark.parametrize("failure", ["timeout", "http", "json"])
def test_service_failures_raise_evidence_error(retrieval, failure):
    def handler(request):
        if failure == "timeout":
            raise httpx.ReadTimeout("Timed out", request=request)
        if failure == "http":
            return httpx.Response(500)
        return httpx.Response(200, text="not-json")

    with pytest.raises(EvidenceError):
        run_assessor(retrieval, handler)


def test_oversized_input_is_rejected_before_http(retrieval, monkeypatch):
    monkeypatch.setattr("app.retrieval.evidence.MAX_PROMPT_BYTES", 1)

    def handler(request):
        pytest.fail("Oversized input must not reach Ollama.")

    with pytest.raises(EvidenceError, match="budget"):
        run_assessor(retrieval, handler)


def test_table_row_selection_preserves_headers_and_conditions(retrieval):
    result = run_assessor(
        retrieval,
        lambda request: model_response(
            {
                "verdict": "supported",
                "spans": [span(start=5, end=5)],
            }
        ),
    )

    assert result.evidence[0].quote == TEXT
    assert "| Plan | Monthly price |" in result.evidence[0].quote
    assert "excluding applicable taxes" in result.evidence[0].quote


def test_overlapping_spans_return_source_only_once(retrieval):
    result = run_assessor(
        retrieval,
        lambda request: model_response(
            {
                "verdict": "supported",
                "spans": [
                    span(start=3, end=5),
                    span(start=5, end=7),
                ],
            }
        ),
    )

    assert len(result.evidence) == 1
    assert result.evidence[0].chunk_id == CHUNK_ID
    assert result.evidence[0].quote == TEXT


def test_same_section_conflict_fails_closed(retrieval):
    with pytest.raises(EvidenceError, match="single source section"):
        run_assessor(
            retrieval,
            lambda request: model_response(
                {
                    "verdict": "conflicting_evidence",
                    "spans": [
                        span(start=3, end=5),
                        span(start=7, end=7),
                    ],
                }
            ),
        )


def test_source_review_removes_irrelevant_initial_selection(retrieval):
    unrelated_id = "e" * 64
    unrelated_text = (
        "## Plan changes\n\nPlan changes take effect at the next billing boundary.\n"
    )
    unrelated_citation = retrieval.hits[0].citation.model_copy(
        update={
            "chunk_id": unrelated_id,
            "chunk_sha256": hashlib.sha256(unrelated_text.encode()).hexdigest(),
            "body_char_start": 0,
            "body_char_end": len(unrelated_text),
        }
    )
    unrelated_hit = RetrievalHit(
        text=unrelated_text,
        similarity=0.7,
        citation=unrelated_citation,
    )
    combined = retrieval.model_copy(update={"hits": (*retrieval.hits, unrelated_hit)})
    calls = []

    def handler(request):
        payload = json.loads(request.content)
        supplied = json.loads(payload["messages"][1]["content"])
        ids = [source["chunk_id"] for source in supplied["evidence"]]
        calls.append(ids)

        if len(ids) == 2:
            return model_response(
                {
                    "verdict": "supported",
                    "spans": [
                        span(),
                        span(chunk_id=unrelated_id, start=3, end=3),
                    ],
                }
            )
        if ids == [CHUNK_ID]:
            return model_response({"verdict": "supported", "spans": [span()]})
        return model_response({"verdict": "unsupported", "spans": []})

    result = run_assessor(combined, handler)

    assert result.verdict == "supported"
    assert [item.chunk_id for item in result.evidence] == [CHUNK_ID]
    assert calls == [
        [CHUNK_ID, unrelated_id],
        [CHUNK_ID],
        [unrelated_id],
    ]


def test_source_review_failure_does_not_return_tentative_support(retrieval):
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1

        if calls == 1:
            return model_response({"verdict": "supported", "spans": [span()]})
        raise httpx.ReadTimeout("Review timed out", request=request)

    with pytest.raises(EvidenceError):
        run_assessor(retrieval, handler)

    assert calls == 2
