"""Internal persistence for ticket audit events."""

from datetime import datetime, timezone
from typing import Literal
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.types.json import Json
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models.audit import TicketAuditEvent
from app.models.enums import TicketStatus


class AuditWriteError(RuntimeError):
    """The server could not persist an audit event."""


def record_ticket_transition(
    session: Session,
    *,
    ticket_id: UUID,
    actor_id: UUID,
    previous: TicketStatus | None,
    current: TicketStatus,
    version: int,
) -> None:
    """Stage a transition in the caller's ticket transaction."""
    session.add(
        TicketAuditEvent(
            ticket_id=ticket_id,
            event_key=f"status:{version}",
            event_type="ticket_transition",
            details={
                "actor_id": str(actor_id),
                "from_state": previous.value if previous is not None else None,
                "to_state": current.value,
                "ticket_version": version,
            },
        )
    )


def persist_tool_event(event: TicketAuditEvent) -> None:
    """Commit one event without holding a transaction across a tool call."""
    try:
        with SessionLocal.begin() as session:
            session.add(event)
    except SQLAlchemyError:
        raise AuditWriteError("Could not persist ticket audit event.") from None


def record_review_decision(
    connection: Connection,
    *,
    ticket_id: UUID,
    run_id: UUID,
    ticket_version: int,
    review_kind: Literal["response", "refund", "account_change", "security"],
    decision_id: UUID,
    reviewer_id: UUID,
    action: Literal["approve", "reject", "handoff"],
    decided_at: datetime,
    draft_edited: bool,
) -> None:
    """Append only approved metadata within the caller's journal transaction."""
    connection.execute(
        """
        INSERT INTO public.ticket_audit_events
            (id, ticket_id, run_id, event_key, event_type, details)
        VALUES (%s, %s, %s, 'decision:accepted', 'review_decision', %s)
        """,
        (
            uuid4(),
            ticket_id,
            run_id,
            Json(
                {
                    "decision_id": str(decision_id),
                    "reviewer_id": str(reviewer_id),
                    "ticket_version": ticket_version,
                    "review_kind": review_kind,
                    "action": action,
                    "decided_at": decided_at.astimezone(timezone.utc).isoformat(),
                    "draft_edited": draft_edited,
                }
            ),
        ),
    )
