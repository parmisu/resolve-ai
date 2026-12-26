"""Staff review response and decision payloads."""

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from app.agents.review_workflow import (
    ReviewAction,
    ReviewDecision,
    ReviewKind,
    ReviewOutcome,
    ReviewPhase,
    ReviewWorkflowError,
)
from app.retrieval.draft_schemas import DraftParagraph, DraftReady
from app.schemas import RequestSchema, ResponseSchema

TicketReviewStatus = Literal[
    ReviewPhase, "expired", "not_started", "not_applicable", "unavailable"
]


class TicketReviewRequest(RequestSchema):
    run_id: UUID
    ticket_version: int = Field(strict=True, ge=1)
    decision_id: UUID
    action: ReviewAction
    reviewed_content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    edited_paragraphs: tuple[DraftParagraph, ...] | None = Field(
        default=None, min_length=1, max_length=4
    )

    @model_validator(mode="after")
    def validate_action(self):
        if self.edited_paragraphs is not None and self.action != "approve":
            raise ValueError("Only an approval can include edited paragraphs.")
        return self

    def to_decision(self, review: ReviewOutcome) -> ReviewDecision:
        draft = None
        if self.edited_paragraphs is not None:
            original = review.item.draft
            if original is None:
                raise ReviewWorkflowError("invalid_draft_edit")

            used_sources = {
                source_id
                for paragraph in self.edited_paragraphs
                for source_id in paragraph.source_ids
            }
            if not used_sources.issubset(
                source.source_id for source in original.sources
            ):
                raise ReviewWorkflowError("invalid_draft_edit")
            draft = DraftReady(
                paragraphs=self.edited_paragraphs,
                sources=tuple(
                    source
                    for source in original.sources
                    if source.source_id in used_sources
                ),
            )

        return ReviewDecision(
            decision_id=self.decision_id,
            action=self.action,
            reviewed_content_sha256=self.reviewed_content_sha256,
            edited_draft=draft,
        )


class TicketReviewRead(ResponseSchema):
    ticket_version: int
    status: TicketReviewStatus
    run_id: UUID | None = None
    kind: ReviewKind | None = None
    content_sha256: str | None = None
    allowed_actions: tuple[ReviewAction, ...] = ()
    original_paragraphs: tuple[DraftParagraph, ...] = ()
    approved_paragraphs: tuple[DraftParagraph, ...] = ()
    decision_id: UUID | None = None
    reviewer_id: UUID | None = None
    decided_at: AwareDatetime | None = None


def review_view(
    ticket_version: int,
    outcome: ReviewOutcome | None,
    status: TicketReviewStatus,
) -> TicketReviewRead:
    if outcome is None:
        return TicketReviewRead(ticket_version=ticket_version, status=status)

    original = outcome.item.draft
    approved = outcome.approved_draft
    allowed_actions: tuple[ReviewAction, ...] = ()
    if status == "pending":
        allowed_actions = (
            ("approve", "reject", "handoff") if original else ("reject", "handoff")
        )
    return TicketReviewRead(
        ticket_version=ticket_version,
        status=status,
        run_id=outcome.item.run_id,
        kind=outcome.item.kind,
        content_sha256=outcome.item.content_sha256,
        original_paragraphs=original.paragraphs if original else (),
        approved_paragraphs=approved.paragraphs if approved else (),
        allowed_actions=allowed_actions,
        decision_id=outcome.decision.decision_id if outcome.decision else None,
        reviewer_id=outcome.reviewer_id,
        decided_at=outcome.decided_at,
    )
