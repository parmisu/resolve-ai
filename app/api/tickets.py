from datetime import datetime, timezone
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Response, status
from psycopg import Error as PsycopgError
from pydantic import ValidationError
from sqlalchemy import String, cast, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm.exc import StaleDataError

from app.agents.review_checkpoints import open_review_workflow
from app.agents.review_workflow import (
    ReviewDecision,
    ReviewOutcome,
    ReviewWorkflowError,
    review_run_id,
)
from app.api.dependencies import CurrentUser, DatabaseSession
from app.api.ticket_analytics import InboxAnalytics, inbox_analytics
from app.api.ticket_evidence import TicketEvidenceRead, cited_sources, recent_activity
from app.api.ticket_review import (
    TicketReviewRead,
    TicketReviewRequest,
    TicketReviewStatus,
    review_view,
)
from app.audit import record_ticket_transition
from app.models import Customer, Ticket, TicketAuditEvent, User
from app.models.enums import TicketCategory, TicketPriority, TicketStatus, UserRole
from app.schemas import (
    InboxTicketRead,
    TicketAssignment,
    TicketAssignmentRead,
    TicketClose,
    TicketCreate,
    TicketDetailRead,
    TicketInboxPage,
    TicketRead,
    TicketTimelineDecision,
    TicketTimelineTransition,
    TicketUpdate,
)
from app.ticket_access import REVIEW_ROLES, ticket_scope

router = APIRouter(
    prefix="/tickets",
    tags=["Tickets"],
    responses={
        401: {"description": "Missing or invalid authentication"},
        403: {"description": "Access denied"},
        404: {"description": "Ticket not found"},
    },
)


def get_customer_id(db: DatabaseSession, user_id: UUID) -> UUID:
    customer_id = db.scalar(select(Customer.id).where(Customer.user_id == user_id))
    if customer_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="A customer profile is required.",
        )
    return customer_id


def scoped_tickets(user: User):
    return (
        select(Ticket)
        .join(Customer, Ticket.customer_id == Customer.id)
        .where(
            ticket_scope(
                actor_id=user.id,
                role=user.role,
                customer_user_id=Customer.user_id,
                assigned_agent_id=Ticket.assigned_agent_id,
            )
        )
    )


@router.post(
    "",
    response_model=TicketRead,
    status_code=status.HTTP_201_CREATED,
    summary="Create a ticket for the authenticated customer",
)
def create_ticket(
    payload: TicketCreate,
    db: DatabaseSession,
    user: CurrentUser,
) -> Ticket:
    if user.role != UserRole.CUSTOMER:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only customers can create tickets through this endpoint.",
        )

    ticket = Ticket(
        customer_id=get_customer_id(db, user.id),
        message=payload.message,
    )
    db.add(ticket)
    db.flush()
    record_ticket_transition(
        db,
        ticket_id=ticket.id,
        actor_id=user.id,
        previous=None,
        current=ticket.status,
        version=ticket.version,
    )
    db.commit()
    db.refresh(ticket)
    return ticket


@router.get(
    "",
    response_model=list[TicketRead],
    summary="List accessible tickets with filters and pagination",
)
def list_tickets(
    db: DatabaseSession,
    user: CurrentUser,
    ticket_status: Annotated[TicketStatus | None, Query(alias="status")] = None,
    category: TicketCategory | None = None,
    priority: TicketPriority | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[Ticket]:
    statement = filtered_tickets(user, ticket_status, category, priority)
    return list(db.scalars(statement.offset(offset).limit(limit)))


def filtered_tickets(
    user: User,
    ticket_status: TicketStatus | None,
    category: TicketCategory | None,
    priority: TicketPriority | None,
):
    statement = scoped_tickets(user)
    if ticket_status is not None:
        statement = statement.where(Ticket.status == ticket_status)
    if category is not None:
        statement = statement.where(Ticket.category == category)
    if priority is not None:
        statement = statement.where(Ticket.priority == priority)
    return statement.order_by(Ticket.created_at.desc(), Ticket.id.desc())


@router.get(
    "/staff/inbox",
    response_model=TicketInboxPage,
    summary="Search and filter the staff ticket inbox",
)
def list_inbox(
    db: DatabaseSession,
    user: CurrentUser,
    response: Response,
    ticket_status: Annotated[TicketStatus | None, Query(alias="status")] = None,
    category: TicketCategory | None = None,
    priority: TicketPriority | None = None,
    q: Annotated[str, Query(max_length=200)] = "",
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    if user.role not in REVIEW_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only staff can view the ticket inbox.",
        )

    statement = filtered_tickets(user, ticket_status, category, priority)
    term = q.strip()
    if term:
        statement = statement.where(
            or_(
                Ticket.message.icontains(term, autoescape=True),
                cast(Ticket.id, String).startswith(term.lower(), autoescape=True),
            )
        )

    tickets = list(db.scalars(statement.offset(offset).limit(limit + 1)))
    response.headers["Cache-Control"] = "no-store"
    return {"items": tickets[:limit], "has_more": len(tickets) > limit}


@router.get(
    "/staff/inbox/analytics",
    response_model=InboxAnalytics,
    summary="Get metrics for tickets visible to the signed-in staff member",
)
def get_inbox_analytics(
    db: DatabaseSession, user: CurrentUser, response: Response
) -> InboxAnalytics:
    if user.role not in REVIEW_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only staff can view the ticket inbox.",
        )
    response.headers["Cache-Control"] = "no-store"
    return inbox_analytics(db, scoped_tickets(user))


def current_review(
    ticket: Ticket, user: User
) -> tuple[ReviewOutcome | None, TicketReviewStatus]:
    if ticket.status in (TicketStatus.RESOLVED, TicketStatus.CLOSED):
        return None, "not_applicable"
    try:
        with open_review_workflow() as workflow:
            outcome = workflow.get(
                actor_id=user.id,
                ticket_id=ticket.id,
                run_id=review_run_id(ticket.id, ticket.version),
            )
    except ReviewWorkflowError as exc:
        if exc.code == "access_denied":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found."
            ) from None
        if exc.code == "review_not_found":
            return None, "not_started"
        return None, "unavailable"
    except (PsycopgError, SQLAlchemyError, ValidationError):
        return None, "unavailable"
    if outcome.phase == "pending" and outcome.item.expires_at <= datetime.now(
        timezone.utc
    ):
        return outcome, "expired"
    return outcome, outcome.phase


def current_review_status(ticket: Ticket, user: User) -> str:
    return current_review(ticket, user)[1]


@router.get(
    "/staff/inbox/{ticket_id}",
    response_model=TicketDetailRead,
    summary="Get a staff ticket with workflow status and recent timeline",
)
def get_inbox_ticket(
    ticket_id: UUID,
    db: DatabaseSession,
    user: CurrentUser,
    response: Response,
):
    ticket = get_staff_ticket(ticket_id, db, user)
    review_status = current_review_status(ticket, user)

    timeline_limit = 50
    events = db.scalars(
        select(TicketAuditEvent)
        .where(
            TicketAuditEvent.ticket_id == ticket.id,
            TicketAuditEvent.event_type.in_(("ticket_transition", "review_decision")),
        )
        .order_by(TicketAuditEvent.recorded_at.desc(), TicketAuditEvent.id.desc())
        .limit(timeline_limit + 1)
    ).all()
    timeline = []
    for event in events[:timeline_limit]:
        fields = {
            "type": event.event_type,
            "recorded_at": event.recorded_at,
            "ticket_version": event.details["ticket_version"],
        }
        if event.event_type == "ticket_transition":
            timeline.append(
                TicketTimelineTransition.model_validate(
                    {
                        **fields,
                        "from_status": event.details.get("from_state"),
                        "to_status": event.details["to_state"],
                    }
                )
            )
        else:
            timeline.append(
                TicketTimelineDecision.model_validate(
                    {**fields, "action": event.details["action"]}
                )
            )

    response.headers["Cache-Control"] = "no-store"
    return TicketDetailRead(
        **InboxTicketRead.model_validate(ticket).model_dump(),
        mandatory_escalation=ticket.mandatory_escalation,
        review_status=review_status,
        timeline=timeline,
        older_events_available=len(events) > timeline_limit,
    )


@router.get(
    "/staff/inbox/{ticket_id}/evidence",
    response_model=TicketEvidenceRead,
    summary="Get cited sources and recorded AI activity for a staff ticket",
)
def get_inbox_evidence(
    ticket_id: UUID,
    db: DatabaseSession,
    user: CurrentUser,
    response: Response,
) -> TicketEvidenceRead:
    ticket = get_staff_ticket(ticket_id, db, user)
    outcome, review_status = current_review(ticket, user)
    sources = cited_sources(outcome)
    source_status = "not_recorded"
    if sources:
        source_status = "available"
    elif review_status == "unavailable":
        source_status = "unavailable"
    elif outcome is not None and outcome.item.kind != "response":
        source_status = "handoff_required"

    steps, calls, older_activity = recent_activity(db, ticket.id)
    response.headers["Cache-Control"] = "no-store"
    return TicketEvidenceRead(
        ticket_version=ticket.version,
        source_status=source_status,
        sources=sources,
        workflow_steps=steps,
        tool_calls=calls,
        older_activity_available=older_activity,
    )


def get_staff_ticket(ticket_id: UUID, db: DatabaseSession, user: CurrentUser) -> Ticket:
    if user.role not in REVIEW_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only staff can view the ticket inbox.",
        )
    return get_ticket(ticket_id=ticket_id, db=db, user=user)


@router.get(
    "/staff/inbox/{ticket_id}/review",
    response_model=TicketReviewRead,
    summary="Get the review for the current ticket version",
)
def get_inbox_review(
    ticket_id: UUID, db: DatabaseSession, user: CurrentUser, response: Response
) -> TicketReviewRead:
    ticket = get_staff_ticket(ticket_id, db, user)
    outcome, review_status = current_review(ticket, user)
    response.headers["Cache-Control"] = "no-store"
    return review_view(ticket.version, outcome, review_status)


@router.post(
    "/staff/inbox/{ticket_id}/review/decisions",
    response_model=TicketReviewRead,
    summary="Record an authorized review decision",
)
def decide_inbox_review(
    ticket_id: UUID,
    payload: TicketReviewRequest,
    db: DatabaseSession,
    user: CurrentUser,
    response: Response,
) -> TicketReviewRead:
    ticket = get_staff_ticket(ticket_id, db, user)
    if (
        ticket.version != payload.ticket_version
        or payload.run_id != review_run_id(ticket.id, ticket.version)
        or ticket.status in (TicketStatus.RESOLVED, TicketStatus.CLOSED)
    ):
        raise HTTPException(status_code=409, detail="stale_ticket")

    try:
        with open_review_workflow() as workflow:
            identity = dict(
                actor_id=user.id, ticket_id=ticket.id, run_id=payload.run_id
            )
            if payload.edited_paragraphs is None:
                decision = ReviewDecision(
                    decision_id=payload.decision_id,
                    action=payload.action,
                    reviewed_content_sha256=payload.reviewed_content_sha256,
                )
            else:
                review = workflow.get(**identity)
                decision = payload.to_decision(review)
            outcome = workflow.resume(**identity, decision=decision)
    except ReviewWorkflowError as exc:
        if exc.code in {"access_denied", "review_not_found"}:
            raise HTTPException(status_code=404, detail="Review not found.") from None
        if exc.code in {
            "stale_ticket",
            "content_mismatch",
            "review_expired",
            "review_already_decided",
            "staff_handoff_required",
        }:
            raise HTTPException(status_code=409, detail=exc.code) from None
        if exc.code == "invalid_draft_edit":
            raise HTTPException(status_code=422, detail=exc.code) from None
        raise HTTPException(status_code=503, detail="review_unavailable") from None
    except (PsycopgError, SQLAlchemyError, ValidationError):
        raise HTTPException(status_code=503, detail="review_unavailable") from None

    response.headers["Cache-Control"] = "no-store"
    return review_view(ticket.version, outcome, outcome.phase)


@router.get(
    "/{ticket_id}",
    response_model=TicketRead,
    summary="Get an accessible ticket by ID",
)
def get_ticket(
    ticket_id: UUID,
    db: DatabaseSession,
    user: CurrentUser,
) -> Ticket:
    ticket = db.scalar(scoped_tickets(user).where(Ticket.id == ticket_id))

    if ticket is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Ticket not found.",
        )

    return ticket


@router.patch(
    "/{ticket_id}",
    response_model=TicketRead,
    summary="Update an accessible ticket",
    responses={
        401: {"description": "Missing or invalid authentication"},
        403: {"description": "Requested change is not permitted"},
        404: {"description": "Ticket not found"},
        409: {"description": "Version conflict or ticket state prevents editing"},
    },
)
def update_ticket(
    ticket_id: UUID,
    payload: TicketUpdate,
    db: DatabaseSession,
    user: CurrentUser,
) -> Ticket:
    ticket = get_ticket(ticket_id=ticket_id, db=db, user=user)
    changes = payload.model_dump(exclude_unset=True, exclude={"version"})

    if user.role == UserRole.CUSTOMER:
        if "priority" in changes:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Customers cannot change ticket priority.",
            )
        if ticket.status != TicketStatus.OPEN:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The message can only be edited while the ticket is open.",
            )
    else:
        if "message" in changes:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Staff cannot rewrite a customer's message.",
            )
        if ticket.status in (TicketStatus.RESOLVED, TicketStatus.CLOSED):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Resolved or closed tickets cannot be edited.",
            )

    if ticket.version != payload.version:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ticket changed. Fetch its latest version and try again.",
        )

    for field_name, value in changes.items():
        setattr(ticket, field_name, value)

    try:
        db.commit()
    except StaleDataError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ticket changed during the update. Fetch it again.",
        ) from None

    db.refresh(ticket)
    return ticket


@router.post(
    "/{ticket_id}/close",
    response_model=TicketRead,
    summary="Close a resolved ticket as a support agent or administrator",
    responses={
        401: {"description": "Missing or invalid authentication"},
        403: {"description": "Only staff can close tickets"},
        404: {"description": "Ticket not found"},
        409: {"description": "Version conflict or ticket is not resolved"},
    },
)
def close_ticket(
    ticket_id: UUID,
    payload: TicketClose,
    db: DatabaseSession,
    user: CurrentUser,
) -> Ticket:
    if user.role not in REVIEW_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only staff can close tickets.",
        )

    ticket = get_ticket(ticket_id=ticket_id, db=db, user=user)

    if ticket.version != payload.version:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ticket changed. Fetch its latest version and try again.",
        )

    if ticket.status != TicketStatus.RESOLVED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only resolved tickets can be closed.",
        )

    previous_status = ticket.status
    ticket.status = TicketStatus.CLOSED
    ticket.closed_at = datetime.now(timezone.utc)

    try:
        db.flush()
        record_ticket_transition(
            db,
            ticket_id=ticket.id,
            actor_id=user.id,
            previous=previous_status,
            current=ticket.status,
            version=ticket.version,
        )
        db.commit()
    except StaleDataError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ticket changed during closing. Fetch it again.",
        ) from None

    db.refresh(ticket)
    return ticket


@router.put(
    "/{ticket_id}/assignment",
    response_model=TicketAssignmentRead,
    summary="Assign a ticket to an active reviewer as an administrator",
)
def assign_ticket(
    ticket_id: UUID,
    payload: TicketAssignment,
    db: DatabaseSession,
    user: CurrentUser,
) -> Ticket:
    if user.role != UserRole.ADMINISTRATOR:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator access is required.",
        )

    if payload.assigned_agent_id is not None:
        reviewer = db.scalar(
            select(User)
            .where(
                User.id == payload.assigned_agent_id,
                User.role == UserRole.SUPPORT_AGENT,
                User.is_active.is_(True),
            )
            .with_for_update(read=True)
        )
        if reviewer is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Choose an active support agent.",
            )

    ticket = get_ticket(ticket_id=ticket_id, db=db, user=user)
    if ticket.version != payload.version or ticket.status == TicketStatus.CLOSED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ticket changed or is closed.",
        )
    ticket.assigned_agent_id = payload.assigned_agent_id
    try:
        db.commit()
    except StaleDataError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ticket changed during assignment. Fetch it again.",
        ) from None
    db.refresh(ticket)
    return ticket
