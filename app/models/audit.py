from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import JSON, DateTime, ForeignKey, Index, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class TicketAuditEvent(Base):
    """Append-only record written by the ticket API and tool router."""

    __tablename__ = "ticket_audit_events"
    __table_args__ = (
        Index("ix_ticket_audit_events_ticket_time", "ticket_id", "recorded_at", "id"),
        UniqueConstraint("run_id", "event_key", name="uq_ticket_audit_run_event"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    ticket_id: Mapped[UUID] = mapped_column(
        ForeignKey("tickets.id", ondelete="RESTRICT"),
        nullable=False,
    )
    run_id: Mapped[UUID | None]
    event_key: Mapped[str] = mapped_column(String(50), nullable=False)
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    details: Mapped[dict[str, str | int | bool | None]] = mapped_column(
        JSON, nullable=False
    )
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
