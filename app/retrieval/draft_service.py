"""Prepare reviewed support drafts without sending customer messages."""

from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, ValidationError

from app.retrieval.draft_review import DraftReview, DraftReviewError
from app.retrieval.draft_schemas import DraftReady
from app.retrieval.drafting import (
    DraftCandidate,
    DraftGenerationError,
    prepare_sources,
)
from app.retrieval.guardrails import (
    EvidenceAssessor,
    GuardrailOutcome,
    guard_retrieval,
)
from app.retrieval.schemas import RetrievalQuery, RetrievalResult

FAILURE_MESSAGE = (
    "A reliable draft could not be prepared. "
    "A support agent needs to review the question and source information."
)


class DraftFailure(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["draft_unavailable"] = "draft_unavailable"
    reason: Literal[
        "generation_failed",
        "candidate_mismatch",
        "review_failed",
        "review_rejected",
    ]
    message: Literal[
        "A reliable draft could not be prepared. "
        "A support agent needs to review the question and source information."
    ] = FAILURE_MESSAGE
    requires_human_review: Literal[True] = True


class DraftGenerator(Protocol):
    def generate(
        self,
        request: RetrievalQuery,
        outcome: GuardrailOutcome,
    ) -> DraftCandidate: ...


class DraftReviewer(Protocol):
    def review(self, candidate: DraftCandidate) -> DraftReview: ...


DraftResult = DraftReady | GuardrailOutcome | DraftFailure


def prepare_draft(
    retrieval: RetrievalResult,
    assessor: EvidenceAssessor,
    generator: DraftGenerator,
    reviewer: DraftReviewer,
) -> DraftResult:
    """Use the same retrieval question throughout the draft pipeline."""
    request = RetrievalQuery(query=retrieval.query)
    outcome = guard_retrieval(retrieval, assessor)

    if outcome.status != "evidence_ready":
        return outcome

    try:
        expected_sources = prepare_sources(outcome)
        candidate = generator.generate(request, outcome)
    except (DraftGenerationError, ValidationError):
        return DraftFailure(reason="generation_failed")

    # A replacement generator must not change the question or evidence.
    if candidate.query != request.query or candidate.sources != expected_sources:
        return DraftFailure(reason="candidate_mismatch")

    used_ids = {
        source_id
        for paragraph in candidate.generated.paragraphs
        for source_id in paragraph.source_ids
    }
    available_ids = {source.source_id for source in expected_sources}
    if not used_ids.issubset(available_ids):
        return DraftFailure(reason="candidate_mismatch")

    try:
        review = DraftReview.model_validate(reviewer.review(candidate))
    except (DraftReviewError, ValidationError):
        return DraftFailure(reason="review_failed")

    expected_numbers = set(range(1, len(candidate.generated.paragraphs) + 1))
    reviewed_numbers = {paragraph.paragraph_number for paragraph in review.paragraphs}
    if reviewed_numbers != expected_numbers:
        return DraftFailure(reason="review_failed")

    if not review.accepted:
        return DraftFailure(reason="review_rejected")

    try:
        return DraftReady(
            paragraphs=candidate.generated.paragraphs,
            sources=tuple(
                source for source in expected_sources if source.source_id in used_ids
            ),
        )
    except ValidationError:
        return DraftFailure(reason="candidate_mismatch")


def render_draft(draft: DraftReady) -> str:
    """Render plain text for internal review; does not deliver a message."""
    lines = ["DRAFT — HUMAN APPROVAL REQUIRED", ""]

    for paragraph in draft.paragraphs:
        references = " ".join(f"[{source_id}]" for source_id in paragraph.source_ids)
        lines.append(f"{paragraph.text} {references}")
        lines.append("")

    lines.append("Sources:")
    for source in draft.sources:
        citation = source.citation
        section = " / ".join(citation.section_path) or "Document introduction"
        lines.append(
            f"[{source.source_id}] {citation.title} "
            f"({citation.document_id}, v{citation.document_version})"
        )
        lines.append(f"Section: {section}")
        lines.append(f"Source: {citation.source_url}")
        lines.append("")

    return "\n".join(lines).rstrip()
