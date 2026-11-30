import json

import httpx
import pytest

from app.retrieval.chunking import sha256_text
from app.retrieval.drafting import (
    DRAFT_MODEL,
    DraftGenerationError,
    OllamaDraftGenerator,
)
from app.retrieval.guardrails import ReviewedEvidence, make_outcome
from app.retrieval.schemas import Citation, RetrievalQuery

TEXT = (
    "The Team plan costs $39 USD per workspace per month, excluding applicable taxes."
)


@pytest.fixture
def outcome():
    citation = Citation(
        document_id="TF-SUB-001",
        title="TaskFlow Subscription Plans",
        document_version="1.0.0",
        source_path="data/knowledge_base/subscription-plans.md",
        source_commit="a" * 40,
        document_sha256="b" * 64,
        section_path=("TaskFlow Subscription Plans", "Available plans"),
        section_anchor="heading-0002",
        chunk_id="c" * 64,
        chunk_sha256=sha256_text(TEXT),
        body_char_start=0,
        body_char_end=len(TEXT),
        ingestion_run_id="00000000-0000-0000-0000-000000000001",
        ingested_at="2026-11-29T00:00:00Z",
    )
    return make_outcome(
        "supported",
        (ReviewedEvidence(quote=TEXT, citation=citation),),
    )


def response_for(text=TEXT, source_ids=None, done_reason="stop"):
    return httpx.Response(
        200,
        json={
            "model": DRAFT_MODEL,
            "done": True,
            "done_reason": done_reason,
            "message": {
                "role": "assistant",
                "content": json.dumps(
                    {
                        "paragraphs": [
                            {
                                "text": text,
                                "source_ids": (
                                    ["S1"] if source_ids is None else source_ids
                                ),
                            }
                        ]
                    }
                ),
            },
        },
    )


def generate(outcome, handler):
    with httpx.Client(
        base_url="http://ollama.test",
        transport=httpx.MockTransport(handler),
    ) as client:
        return OllamaDraftGenerator(client).generate(
            RetrievalQuery(query="How much does the Team plan cost?"),
            outcome,
        )


def test_generation_preserves_application_owned_sources(outcome):
    def handler(request):
        payload = json.loads(request.content)
        supplied = json.loads(payload["messages"][1]["content"])

        assert payload["stream"] is False
        assert payload["format"]["type"] == "object"
        assert supplied["sources"][0]["source_id"] == "S1"
        assert supplied["sources"][0]["text"] == TEXT
        assert "source_url" not in supplied["sources"][0]

        return response_for()

    candidate = generate(outcome, handler)

    assert candidate.generated.paragraphs[0].source_ids == ("S1",)
    assert candidate.sources[0].citation == outcome.evidence[0].citation
    assert candidate.sources[0].quote == TEXT


@pytest.mark.parametrize(
    "reason",
    [
        "unsupported",
        "account_lookup_required",
        "retrieval_unavailable",
    ],
)
def test_non_supported_outcomes_never_call_model(reason):
    def handler(request):
        pytest.fail("Generation must not run for this outcome.")

    with pytest.raises(DraftGenerationError):
        generate(make_outcome(reason), handler)


def test_unknown_reference_is_rejected(outcome):
    with pytest.raises(DraftGenerationError, match="unknown source"):
        generate(
            outcome,
            lambda request: response_for(source_ids=["S2"]),
        )


def test_missing_reference_is_rejected(outcome):
    with pytest.raises(DraftGenerationError, match="schema"):
        generate(
            outcome,
            lambda request: response_for(source_ids=[]),
        )


@pytest.mark.parametrize(
    "text",
    [
        "Read https://invented.example for pricing.",
        "The plan costs $39. [S1]",
        "See [pricing](https://invented.example).",
    ],
)
def test_model_written_links_and_markers_are_rejected(outcome, text):
    with pytest.raises(DraftGenerationError, match="rendered"):
        generate(outcome, lambda request: response_for(text=text))


def test_truncated_response_is_rejected(outcome):
    with pytest.raises(DraftGenerationError, match="Incomplete"):
        generate(
            outcome,
            lambda request: response_for(done_reason="length"),
        )


@pytest.mark.parametrize("failure", ["timeout", "http", "json"])
def test_service_failures_do_not_return_candidates(outcome, failure):
    def handler(request):
        if failure == "timeout":
            raise httpx.ReadTimeout("Timed out", request=request)
        if failure == "http":
            return httpx.Response(500)
        return httpx.Response(200, text="not-json")

    with pytest.raises(DraftGenerationError):
        generate(outcome, handler)


def test_modified_reviewed_source_is_rejected_before_generation(outcome):
    modified = outcome.evidence[0].model_copy(update={"quote": "The plan is free."})
    changed = outcome.model_copy(update={"evidence": (modified,)})

    def handler(request):
        pytest.fail("Inconsistent evidence must not reach the model.")

    with pytest.raises(DraftGenerationError, match="inconsistent"):
        generate(changed, handler)


def test_oversized_input_is_rejected_before_generation(outcome, monkeypatch):
    monkeypatch.setattr("app.retrieval.drafting.MAX_PROMPT_BYTES", 1)

    def handler(request):
        pytest.fail("Oversized input must not reach the model.")

    with pytest.raises(DraftGenerationError, match="budget"):
        generate(outcome, handler)
