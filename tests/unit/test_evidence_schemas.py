import pytest
from pydantic import ValidationError

from app.retrieval.evidence_schemas import EvidenceAssessment


def quote(chunk_id="a" * 64, text="The Team plan costs $39 monthly."):
    return {"chunk_id": chunk_id, "quote": text}


def test_supported_requires_quoted_evidence():
    with pytest.raises(ValidationError):
        EvidenceAssessment.model_validate({"verdict": "supported", "evidence": []})


def test_supported_accepts_structured_evidence():
    assessment = EvidenceAssessment.model_validate(
        {"verdict": "supported", "evidence": [quote()]}
    )

    assert assessment.verdict == "supported"
    assert assessment.evidence[0].chunk_id == "a" * 64


@pytest.mark.parametrize(
    "verdict",
    [
        "clarification_required",
        "unsupported",
        "account_lookup_required",
        "human_review_required",
    ],
)
def test_non_answer_verdicts_require_empty_evidence(verdict):
    assessment = EvidenceAssessment.model_validate({"verdict": verdict, "evidence": []})
    assert assessment.evidence == ()

    with pytest.raises(ValidationError):
        EvidenceAssessment.model_validate({"verdict": verdict, "evidence": [quote()]})


def test_conflict_requires_two_distinct_quotes():
    with pytest.raises(ValidationError):
        EvidenceAssessment.model_validate(
            {"verdict": "conflicting_evidence", "evidence": [quote()]}
        )

    assessment = EvidenceAssessment.model_validate(
        {
            "verdict": "conflicting_evidence",
            "evidence": [
                quote(),
                quote("b" * 64, "The Team plan costs $49 monthly."),
            ],
        }
    )
    assert len(assessment.evidence) == 2


def test_duplicate_quotes_are_rejected():
    with pytest.raises(ValidationError):
        EvidenceAssessment.model_validate(
            {
                "verdict": "conflicting_evidence",
                "evidence": [quote(), quote()],
            }
        )


@pytest.mark.parametrize("text", ["", " \n\t"])
def test_blank_quotes_are_rejected(text):
    with pytest.raises(ValidationError):
        EvidenceAssessment.model_validate(
            {
                "verdict": "supported",
                "evidence": [quote(text=text)],
            }
        )


def test_unknown_chunk_id_format_is_rejected():
    with pytest.raises(ValidationError):
        EvidenceAssessment.model_validate(
            {
                "verdict": "supported",
                "evidence": [quote(chunk_id="invented-document")],
            }
        )


def test_missing_evidence_field_is_rejected():
    with pytest.raises(ValidationError):
        EvidenceAssessment.model_validate({"verdict": "unsupported"})


def test_extra_model_fields_are_rejected():
    with pytest.raises(ValidationError):
        EvidenceAssessment.model_validate(
            {
                "verdict": "supported",
                "evidence": [quote()],
                "answer": "Your refund has been processed.",
            }
        )


def test_unknown_verdict_is_rejected():
    with pytest.raises(ValidationError):
        EvidenceAssessment.model_validate(
            {"verdict": "probably_supported", "evidence": []}
        )
