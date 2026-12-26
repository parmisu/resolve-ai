"""Staff metrics from the scoped ticket set and recorded review decisions."""

from sqlalchemy import Select, extract, func, select
from sqlalchemy.orm import Session

from app.models import Ticket, TicketAuditEvent
from app.models.enums import TicketStatus
from app.schemas import ResponseSchema


class TicketStatusCount(ResponseSchema):
    status: TicketStatus
    count: int


class InboxAnalytics(ResponseSchema):
    total_tickets: int
    status_mix: list[TicketStatusCount]
    # The current workflow stores approvals, but has no customer delivery event.
    average_first_response_seconds: float | None = None
    average_first_approval_seconds: float | None
    tickets_with_approval: int
    accepted_suggestions: int
    reviewed_suggestions: int
    suggestion_acceptance_rate: float | None
    unclassified_review_decisions: int


def inbox_analytics(db: Session, ticket_scope: Select) -> InboxAnalytics:
    scoped = ticket_scope.with_only_columns(
        Ticket.id, Ticket.status, Ticket.created_at
    ).cte("analytics_scope")
    event = TicketAuditEvent
    action = event.details["action"].as_string()
    kind = event.details["review_kind"].as_string()
    suggestion = kind == "response"
    reviews = (
        select(
            event.ticket_id,
            func.min(event.recorded_at)
            .filter(action == "approve", event.recorded_at >= scoped.c.created_at)
            .label("first_approval"),
            func.count().filter(suggestion, action == "approve").label("accepted"),
            func.count()
            .filter(suggestion, action.in_(("approve", "reject", "handoff")))
            .label("reviewed"),
            func.count().filter(kind.is_(None)).label("unclassified"),
        )
        .join(scoped, scoped.c.id == event.ticket_id)
        .where(event.event_type == "review_decision")
        .group_by(event.ticket_id)
        .subquery()
    )
    rows = db.execute(
        select(
            scoped.c.status,
            func.count().label("ticket_count"),
            func.count(reviews.c.first_approval).label("timed_tickets"),
            func.coalesce(
                func.sum(
                    extract("epoch", reviews.c.first_approval - scoped.c.created_at)
                ),
                0,
            ).label("approval_seconds"),
            func.coalesce(func.sum(reviews.c.accepted), 0).label("accepted"),
            func.coalesce(func.sum(reviews.c.reviewed), 0).label("reviewed"),
            func.coalesce(func.sum(reviews.c.unclassified), 0).label("unclassified"),
        )
        .outerjoin(reviews, reviews.c.ticket_id == scoped.c.id)
        .group_by(scoped.c.status)
    ).all()

    counts = {row.status: row.ticket_count for row in rows}
    timed = sum(row.timed_tickets for row in rows)
    accepted = sum(row.accepted for row in rows)
    reviewed = sum(row.reviewed for row in rows)
    return InboxAnalytics(
        total_tickets=sum(counts.values()),
        status_mix=[
            TicketStatusCount(status=status, count=counts.get(status, 0))
            for status in TicketStatus
        ],
        average_first_approval_seconds=(
            float(sum(row.approval_seconds for row in rows) / timed) if timed else None
        ),
        tickets_with_approval=timed,
        accepted_suggestions=accepted,
        reviewed_suggestions=reviewed,
        suggestion_acceptance_rate=accepted / reviewed if reviewed else None,
        unclassified_review_decisions=sum(row.unclassified for row in rows),
    )
