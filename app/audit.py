"""Internal persistence for ticket audit events."""

from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models.audit import TicketAuditEvent
from app.models.enums import TicketStatus


class AuditWriteError(RuntimeError):
    """The server could not persist the tool audit trail."""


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
