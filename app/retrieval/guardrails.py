"""Convert retrieval and evidence assessments into safe review outcomes."""

from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.retrieval.chunking import sha256_text
from app.retrieval.evidence import EvidenceError, validate_quotes
from app.retrieval.evidence_schemas import EvidenceAssessment
from app.retrieval.request_scope import requires_account_lookup
from app.retrieval.schemas import (
    Citation,
    RetrievalResult,
    RetrievalSuccess,
)

GuardrailReason = Literal[
    "supported",
    "clarification_required",
    "unsupported",
    "conflicting_evidence",
    "account_lookup_required",
    "human_review_required",
    "retrieval_unavailable",
    "assessment_unavailable",
    "invalid_evidence",
]

SAFE_MESSAGES = {
    "supported": (
        "Relevant source excerpts are available for a support agent to review."
    ),
    "clarification_required": (
        "Could you clarify which TaskFlow feature or issue you mean? "
        "Please do not include passwords, authentication codes, or payment details."
    ),
    "unsupported": (
        "I don't have enough verified information in the available "
        "documentation to answer this reliably. "
        "A support agent can review the question."
    ),
    "conflicting_evidence": (
        "The available documentation contains conflicting information "
        "relevant to this question. A support agent needs to review it "
        "before a reliable answer can be provided."
    ),
    "account_lookup_required": (
        "Public documentation cannot verify your account or transaction details. "
        "An authorized account lookup is needed before this can be answered."
    ),
    "human_review_required": (
        "This request needs a support agent's review. "
        "No account changes or refunds have been performed by this assistant. "
        "Please do not share passwords, authentication codes, or payment details."
    ),
    "retrieval_unavailable": (
        "I couldn't access verified information right now. "
        "Please try again later or contact a support agent."
    ),
    "assessment_unavailable": (
        "I couldn't verify whether the available information answers "
        "your question. A support agent can review it."
    ),
    "invalid_evidence": (
        "I couldn't verify the source information reliably. "
        "A support agent needs to review this before an answer is provided."
    ),
}


class ReviewedEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    quote: str = Field(min_length=1, max_length=6000, pattern=r"\S")
    citation: Citation


class GuardrailOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["evidence_ready", "abstained", "unavailable"]
    reason: GuardrailReason
    message: str
    evidence: tuple[ReviewedEvidence, ...] = Field(default=(), max_length=6)
    requires_human_review: Literal[True] = True

    @model_validator(mode="after")
    def enforce_consistency(self):
        unavailable_reasons = {
            "retrieval_unavailable",
            "assessment_unavailable",
            "invalid_evidence",
        }

        if self.reason == "supported":
            expected_status = "evidence_ready"
            if not self.evidence:
                raise ValueError("Supported outcomes require evidence.")
        else:
            expected_status = (
                "unavailable" if self.reason in unavailable_reasons else "abstained"
            )
            if self.evidence:
                raise ValueError("Non-supported outcomes must omit evidence.")

        if self.status != expected_status:
            raise ValueError("Outcome status does not match its reason.")
        if self.message != SAFE_MESSAGES[self.reason]:
            raise ValueError("Outcome must use the approved message.")

        return self


class EvidenceAssessor(Protocol):
    def assess(
        self,
        retrieval: RetrievalSuccess,
    ) -> EvidenceAssessment: ...


def make_outcome(
    reason: GuardrailReason,
    evidence: tuple[ReviewedEvidence, ...] = (),
) -> GuardrailOutcome:
    if reason == "supported":
        status = "evidence_ready"
    elif reason in {
        "retrieval_unavailable",
        "assessment_unavailable",
        "invalid_evidence",
    }:
        status = "unavailable"
    else:
        status = "abstained"

    return GuardrailOutcome(
        status=status,
        reason=reason,
        message=SAFE_MESSAGES[reason],
        evidence=evidence,
    )


def guard_retrieval(
    retrieval: RetrievalResult,
    assessor: EvidenceAssessor,
) -> GuardrailOutcome:
    """Return a review-only outcome; never send messages or perform actions."""
    if requires_account_lookup(retrieval.query):
        return make_outcome("account_lookup_required")
    if retrieval.status == "empty":
        return make_outcome("unsupported")

    if retrieval.status == "unavailable":
        return make_outcome("retrieval_unavailable")

    # Recheck content consistency before sending evidence to the assessor.
    # RetrievalTool performs the fuller database/provenance validation.
    for hit in retrieval.hits:
        if (
            sha256_text(hit.text) != hit.citation.chunk_sha256
            or hit.citation.body_char_end - hit.citation.body_char_start
            != len(hit.text)
        ):
            return make_outcome("invalid_evidence")

    try:
        assessment = assessor.assess(retrieval)
    except EvidenceError:
        return make_outcome("assessment_unavailable")

    # Validate again at the application boundary, including fake/replaced
    # assessor implementations used in tests or future integrations.
    try:
        assessment = EvidenceAssessment.model_validate(assessment)
        validate_quotes(assessment, retrieval)
    except (EvidenceError, ValueError, TypeError):
        return make_outcome("invalid_evidence")

    if assessment.verdict != "supported":
        return make_outcome(assessment.verdict)

    sources = {hit.citation.chunk_id: hit.citation for hit in retrieval.hits}
    evidence = tuple(
        ReviewedEvidence(
            quote=item.quote,
            citation=sources[item.chunk_id],
        )
        for item in assessment.evidence
    )
    return make_outcome("supported", evidence)
