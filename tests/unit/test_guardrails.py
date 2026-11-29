from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from app.retrieval.chunking import sha256_text
from app.retrieval.evidence import EvidenceError
from app.retrieval.evidence_schemas import EvidenceAssessment
from app.retrieval.guardrails import (
    GuardrailOutcome,
    guard_retrieval,
)
from app.retrieval.schemas import (
    Citation,
    RetrievalEmpty,
    RetrievalHit,
    RetrievalSuccess,
    RetrievalUnavailable,
)

TEXT = "The Team plan costs $39 monthly per workspace."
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
        chunk_sha256=sha256_text(TEXT),
        body_char_start=0,
        body_char_end=len(TEXT),
        ingestion_run_id="00000000-0000-0000-0000-000000000001",
        ingested_at="2026-11-29T00:00:00Z",
    )
    return RetrievalSuccess(
        query="How much does the Team plan cost?",
        profile_id="d" * 64,
        hits=(RetrievalHit(text=TEXT, similarity=0.8, citation=citation),),
    )


def supported_assessor():
    assessor = Mock()
    assessor.assess.return_value = EvidenceAssessment.model_validate(
        {
            "verdict": "supported",
            "evidence": [{"chunk_id": CHUNK_ID, "quote": TEXT}],
        }
    )
    return assessor


def test_supported_evidence_is_review_only(retrieval):
    result = guard_retrieval(retrieval, supported_assessor())

    assert result.status == "evidence_ready"
    assert result.reason == "supported"
    assert result.requires_human_review is True
    assert result.evidence[0].quote == TEXT
    assert result.evidence[0].citation == retrieval.hits[0].citation


def test_empty_retrieval_skips_model():
    assessor = Mock()
    retrieval = RetrievalEmpty(
        query="Unknown feature",
        profile_id="d" * 64,
        reason="below_similarity_threshold",
    )

    result = guard_retrieval(retrieval, assessor)

    assert result.status == "abstained"
    assert result.reason == "unsupported"
    assert result.evidence == ()
    assessor.assess.assert_not_called()


def test_retrieval_failure_is_not_reported_as_missing_knowledge():
    assessor = Mock()
    retrieval = RetrievalUnavailable(
        query="Team price",
        reason="database_unavailable",
    )

    result = guard_retrieval(retrieval, assessor)

    assert result.status == "unavailable"
    assert result.reason == "retrieval_unavailable"
    assessor.assess.assert_not_called()


@pytest.mark.parametrize(
    "verdict",
    [
        "unsupported",
        "clarification_required",
        "account_lookup_required",
        "human_review_required",
    ],
)
def test_non_supported_decisions_have_no_answer_evidence(retrieval, verdict):
    assessor = Mock()
    assessor.assess.return_value = EvidenceAssessment(verdict=verdict, evidence=())

    result = guard_retrieval(retrieval, assessor)

    assert result.status == "abstained"
    assert result.reason == verdict
    assert result.evidence == ()
    assert result.requires_human_review is True


def test_model_failure_returns_safe_unavailable_message(retrieval):
    assessor = Mock()
    assessor.assess.side_effect = EvidenceError("Internal service details")

    result = guard_retrieval(retrieval, assessor)

    assert result.reason == "assessment_unavailable"
    assert "Internal service details" not in result.message
    assert result.evidence == ()


def test_invented_quote_from_replacement_assessor_is_rejected(retrieval):
    assessor = Mock()
    assessor.assess.return_value = EvidenceAssessment.model_validate(
        {
            "verdict": "supported",
            "evidence": [{"chunk_id": CHUNK_ID, "quote": "The plan is free."}],
        }
    )

    result = guard_retrieval(retrieval, assessor)

    assert result.reason == "invalid_evidence"
    assert result.evidence == ()


def test_modified_evidence_is_rejected_before_model_call(retrieval):
    assessor = Mock()
    changed_hit = retrieval.hits[0].model_copy(update={"text": "Modified source text."})
    changed_retrieval = retrieval.model_copy(update={"hits": (changed_hit,)})

    result = guard_retrieval(changed_retrieval, assessor)

    assert result.reason == "invalid_evidence"
    assessor.assess.assert_not_called()


def test_customer_message_cannot_bypass_approved_templates():
    with pytest.raises(ValidationError):
        GuardrailOutcome(
            status="abstained",
            reason="unsupported",
            message="Your refund has been completed.",
        )


def test_human_review_cannot_be_disabled(retrieval):
    result = guard_retrieval(retrieval, supported_assessor())
    payload = result.model_dump()
    payload["requires_human_review"] = False

    with pytest.raises(ValidationError):
        GuardrailOutcome.model_validate(payload)


def test_personal_payment_routes_before_evidence_assessment(retrieval):
    assessor = Mock()
    personal_question = retrieval.model_copy(
        update={"query": ("Why was my credit card charged $78 for TaskFlow yesterday?")}
    )

    result = guard_retrieval(personal_question, assessor)

    assert result.status == "abstained"
    assert result.reason == "account_lookup_required"
    assert result.evidence == ()
    assert result.requires_human_review is True
    assessor.assess.assert_not_called()
