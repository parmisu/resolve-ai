import json

import httpx
import pytest

from app.retrieval.chunking import sha256_text
from app.retrieval.draft_review import (
    REVIEW_MODEL,
    DraftReviewError,
    OllamaDraftReviewer,
)
from app.retrieval.draft_schemas import (
    DraftParagraph,
    DraftSource,
    GeneratedDraft,
)
from app.retrieval.drafting import DraftCandidate
from app.retrieval.schemas import Citation

TEXT = (
    "The Team plan costs $39 USD per workspace per month, excluding applicable taxes."
)


@pytest.fixture
def candidate():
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
    return DraftCandidate(
        query="How much does the Team plan cost?",
        generated=GeneratedDraft(
            paragraphs=(DraftParagraph(text=TEXT, source_ids=("S1",)),)
        ),
        sources=(DraftSource(source_id="S1", quote=TEXT, citation=citation),),
    )


def review_response(
    verdict="supported",
    *,
    addresses_question=True,
    numbers=(1,),
    done_reason="stop",
):
    return httpx.Response(
        200,
        json={
            "model": REVIEW_MODEL,
            "done": True,
            "done_reason": done_reason,
            "message": {
                "role": "assistant",
                "content": json.dumps(
                    {
                        "addresses_question": addresses_question,
                        "paragraphs": [
                            {
                                "paragraph_number": number,
                                "verdict": verdict,
                            }
                            for number in numbers
                        ],
                    }
                ),
            },
        },
    )


def run_review(candidate, handler):
    with httpx.Client(
        base_url="http://ollama.test",
        transport=httpx.MockTransport(handler),
    ) as client:
        return OllamaDraftReviewer(client).review(candidate)


def test_review_receives_question_and_cited_evidence(candidate):
    def handler(request):
        payload = json.loads(request.content)
        supplied = json.loads(payload["messages"][1]["content"])

        assert supplied["question"] == candidate.query
        assert supplied["paragraphs"][0]["cited_sources"] == [
            {"source_id": "S1", "text": TEXT}
        ]
        return review_response()

    result = run_review(candidate, handler)
    assert result.accepted is True


@pytest.mark.parametrize(
    "verdict",
    [
        "unsupported_claim",
        "omitted_conditions",
        "irrelevant",
        "action_claim",
        "unsafe_request",
    ],
)
def test_rejected_paragraph_prevents_acceptance(candidate, verdict):
    result = run_review(
        candidate,
        lambda request: review_response(verdict),
    )

    assert result.accepted is False


def test_incomplete_answer_prevents_acceptance(candidate):
    result = run_review(
        candidate,
        lambda request: review_response(addresses_question=False),
    )

    assert result.accepted is False


@pytest.mark.parametrize("numbers", [(), (1, 1), (2,), (1, 2)])
def test_missing_duplicate_or_extra_reviews_are_rejected(candidate, numbers):
    with pytest.raises(DraftReviewError):
        run_review(
            candidate,
            lambda request: review_response(numbers=numbers),
        )


def test_truncated_review_is_rejected(candidate):
    with pytest.raises(DraftReviewError):
        run_review(
            candidate,
            lambda request: review_response(done_reason="length"),
        )


@pytest.mark.parametrize("failure", ["timeout", "http", "json"])
def test_review_failures_raise_error(candidate, failure):
    def handler(request):
        if failure == "timeout":
            raise httpx.ReadTimeout("Timed out", request=request)
        if failure == "http":
            return httpx.Response(500)
        return httpx.Response(200, text="not-json")

    with pytest.raises(DraftReviewError):
        run_review(candidate, handler)


def test_input_budget_is_checked_before_http(candidate, monkeypatch):
    monkeypatch.setattr("app.retrieval.draft_review.MAX_PROMPT_BYTES", 1)

    def handler(request):
        pytest.fail("Oversized input must not reach Ollama.")

    with pytest.raises(DraftReviewError, match="budget"):
        run_review(candidate, handler)
