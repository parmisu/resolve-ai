"""Typed, allowlisted evidence for the staff ticket view."""

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents.classification_schemas import ClassificationRoute
from app.agents.review_workflow import ReviewOutcome
from app.agents.tool_routing import ToolName
from app.models import TicketAuditEvent
from app.retrieval.draft_schemas import SourceId


class CitedSource(BaseModel):
    source_id: SourceId
    title: str
    section_path: tuple[str, ...]
    document_version: str
    quote: str
    source_url: str


class WorkflowStep(BaseModel):
    run_id: UUID
    recorded_at: AwareDatetime
    route: ClassificationRoute
    status: Literal[
        "running",
        "tools_completed",
        "handoff_required",
        "clarification_required",
        "failed",
    ]
    reason: (
        Literal[
            "tools_completed",
            "mandatory_escalation",
            "clarification_required",
            "invalid_request",
            "budget_exceeded",
            "tool_exception",
            "invalid_tool_result",
            "tool_failed",
        ]
        | None
    ) = None
    fallback: Literal["none", "human_review", "stop"] | None = None


class ToolCall(BaseModel):
    run_id: UUID
    recorded_at: AwareDatetime
    tool: ToolName
    attempt: int = Field(strict=True, ge=1, le=4)
    outcome: Literal["started", "ok", "empty", "error", "skipped"]
    duration_ms: int | None = Field(default=None, strict=True, ge=0)
    error_code: (
        Literal[
            "invalid_request",
            "attempt_budget_exhausted",
            "deadline_exceeded",
            "dependency_timeout",
            "dependency_connection_failed",
            "tool_failed",
            "tool_exception",
            "invalid_tool_result",
        ]
        | None
    ) = None
    retryable: bool = Field(default=False, strict=True)


class TicketEvidenceRead(BaseModel):
    ticket_version: int
    source_status: Literal[
        "available", "not_recorded", "handoff_required", "unavailable"
    ]
    sources: list[CitedSource]
    workflow_steps: list[WorkflowStep]
    tool_calls: list[ToolCall]
    older_activity_available: bool


def cited_sources(outcome: ReviewOutcome | None) -> list[CitedSource]:
    if outcome is None or outcome.item.draft is None:
        return []
    draft = outcome.approved_draft or outcome.item.draft
    return [
        CitedSource(
            source_id=source.source_id,
            title=source.citation.title,
            section_path=source.citation.section_path,
            document_version=source.citation.document_version,
            quote=source.quote,
            source_url=source.citation.source_url,
        )
        for source in draft.sources
    ]


def recent_activity(
    db: Session, ticket_id: UUID
) -> tuple[list[WorkflowStep], list[ToolCall], bool]:
    limit = 100
    events = db.scalars(
        select(TicketAuditEvent)
        .where(
            TicketAuditEvent.ticket_id == ticket_id,
            TicketAuditEvent.run_id.is_not(None),
            TicketAuditEvent.event_type.in_(
                ("router_transition", "tool_attempt_started", "tool_attempt_finished")
            ),
        )
        .order_by(TicketAuditEvent.recorded_at.desc(), TicketAuditEvent.id.desc())
        .limit(limit + 1)
    ).all()
    steps = []
    calls = {}
    for event in events[:limit]:
        fields = {"run_id": event.run_id, "recorded_at": event.recorded_at}
        details = event.details
        try:
            if event.event_type == "router_transition":
                steps.append(
                    WorkflowStep.model_validate(
                        {
                            **fields,
                            "route": details.get("route"),
                            "status": details.get("to_state"),
                            "reason": details.get("reason"),
                            "fallback": details.get("fallback_route"),
                        }
                    )
                )
                continue

            finished = event.event_type == "tool_attempt_finished"
            call = ToolCall.model_validate(
                {
                    **fields,
                    "tool": details.get("tool"),
                    "attempt": details.get("attempt"),
                    "outcome": details.get("outcome") if finished else "started",
                    "duration_ms": details.get("duration_ms") if finished else None,
                    "error_code": details.get("error_code") if finished else None,
                    "retryable": details.get("retryable", False) if finished else False,
                }
            )
        except ValidationError:
            # Older or malformed audit records cannot introduce new display fields.
            continue

        key = (call.run_id, call.attempt)
        if key not in calls or (finished and calls[key].outcome == "started"):
            calls[key] = call

    return (
        steps,
        sorted(calls.values(), key=lambda call: call.recorded_at, reverse=True),
        len(events) > limit,
    )
