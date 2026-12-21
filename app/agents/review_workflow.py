"""Durable human-review boundary for prepared ticket work."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from typing import Literal, NotRequired, TypedDict
from uuid import UUID, uuid4

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import Customer, Ticket, User
from app.models.enums import TicketStatus
from app.retrieval.draft_schemas import DraftReady
from app.ticket_access import REVIEW_ROLES, ticket_scope

ReviewKind = Literal["response", "refund", "account_change", "security"]
ReviewAction = Literal["approve", "reject", "handoff"]
ReviewPhase = Literal["pending", "approved_for_delivery", "rejected", "handed_off"]


class ReviewItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: UUID
    ticket_id: UUID
    ticket_version: int = Field(strict=True, ge=1)
    kind: ReviewKind
    draft: DraftReady | None
    expires_at: AwareDatetime

    @property
    def content_sha256(self) -> str:
        payload = self.model_dump_json(round_trip=True)
        return sha256(payload.encode("utf-8")).hexdigest()


class ReviewDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    decision_id: UUID
    action: ReviewAction
    reviewed_content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    edited_draft: DraftReady | None = None


class ReviewOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    item: ReviewItem
    phase: ReviewPhase
    decision: ReviewDecision | None = None
    reviewer_id: UUID | None = None
    decided_at: AwareDatetime | None = None

    @property
    def approved_draft(self) -> DraftReady | None:
        if self.phase != "approved_for_delivery" or self.decision is None:
            return None
        return self.decision.edited_draft or self.item.draft


class ReviewWorkflowError(RuntimeError):
    """A stable failure code for trusted callers."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class ReviewState(TypedDict):
    item_json: str
    phase: NotRequired[ReviewPhase]
    decision_json: NotRequired[str]
    reviewer_id: NotRequired[str]
    decided_at: NotRequired[str | None]


def _validate_decision(item: ReviewItem, decision: ReviewDecision) -> None:
    if decision.reviewed_content_sha256 != item.content_sha256:
        raise ReviewWorkflowError("content_mismatch")
    if decision.action == "approve" and item.kind != "response":
        raise ReviewWorkflowError("staff_handoff_required")

    if decision.edited_draft is not None:
        if decision.action != "approve" or item.draft is None:
            raise ReviewWorkflowError("invalid_draft_edit")
        original_sources = {source.source_id: source for source in item.draft.sources}
        if any(
            original_sources.get(source.source_id) != source
            for source in decision.edited_draft.sources
        ):
            raise ReviewWorkflowError("invalid_draft_edit")


def _human_review(state: ReviewState) -> dict:
    item = ReviewItem.model_validate_json(state["item_json"])
    # LangGraph re-enters this node on resume. The preview metadata is pure.
    resume = interrupt(
        {
            "run_id": str(item.run_id),
            "ticket_id": str(item.ticket_id),
            "kind": item.kind,
            "content_sha256": item.content_sha256,
        }
    )
    decision = ReviewDecision.model_validate_json(resume["decision_json"])
    _validate_decision(item, decision)

    return {
        "phase": {
            "approve": "approved_for_delivery",
            "reject": "rejected",
            "handoff": "handed_off",
        }[decision.action],
        "decision_json": decision.model_dump_json(round_trip=True),
        "reviewer_id": resume["reviewer_id"],
        "decided_at": resume.get("decided_at"),
    }


class ReviewWorkflow:
    """Internal entry point. Actor IDs must come from authenticated application code."""

    def __init__(
        self,
        checkpointer: BaseCheckpointSaver,
        *,
        session_factory: Callable[[], Session] = SessionLocal,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        graph = StateGraph(ReviewState)
        graph.add_node("human_review", _human_review)
        graph.add_edge(START, "human_review")
        graph.add_edge("human_review", END)
        self._graph = graph.compile(checkpointer=checkpointer)
        self._session_factory = session_factory
        self._clock = clock

    @contextmanager
    def _ticket(self, actor_id: UUID, ticket_id: UUID) -> Iterator[Ticket]:
        """Serialize reviews of the ticket against other reviews and ticket edits."""
        with self._session_factory() as session, session.begin():
            user = session.get(User, actor_id, with_for_update={"read": True})
            if user is None or not user.is_active or user.role not in REVIEW_ROLES:
                raise ReviewWorkflowError("access_denied")
            ticket = session.scalar(
                select(Ticket)
                .join(Customer, Ticket.customer_id == Customer.id)
                .where(
                    Ticket.id == ticket_id,
                    ticket_scope(
                        actor_id=user.id,
                        role=user.role,
                        customer_user_id=Customer.user_id,
                        assigned_agent_id=Ticket.assigned_agent_id,
                    ),
                )
                .with_for_update(of=Ticket)
            )
            if ticket is None:
                raise ReviewWorkflowError("access_denied")
            yield ticket

    @staticmethod
    def _config(run_id: UUID) -> dict:
        return {"configurable": {"thread_id": f"ticket-review:{run_id}"}}

    def _read(self, run_id: UUID, ticket_id: UUID):
        snapshot = self._graph.get_state(self._config(run_id))
        if not snapshot.values or "item_json" not in snapshot.values:
            raise ReviewWorkflowError("review_not_found")
        item = ReviewItem.model_validate_json(snapshot.values["item_json"])
        if item.ticket_id != ticket_id or item.run_id != run_id:
            raise ReviewWorkflowError("review_not_found")
        return item, snapshot

    @staticmethod
    def _outcome(item: ReviewItem, snapshot) -> ReviewOutcome:
        if snapshot.interrupts:
            return ReviewOutcome(item=item, phase="pending")
        if "decision_json" not in snapshot.values:
            raise ReviewWorkflowError("review_incomplete")
        return ReviewOutcome(
            item=item,
            phase=snapshot.values["phase"],
            decision=ReviewDecision.model_validate_json(
                snapshot.values["decision_json"]
            ),
            reviewer_id=snapshot.values.get("reviewer_id"),
            decided_at=snapshot.values.get("decided_at"),
        )

    @staticmethod
    def _validate_ticket(ticket: Ticket, item: ReviewItem) -> None:
        if ticket.version != item.ticket_version or ticket.status in {
            TicketStatus.RESOLVED,
            TicketStatus.CLOSED,
        }:
            raise ReviewWorkflowError("stale_ticket")
        if ticket.mandatory_escalation and item.kind == "response":
            raise ReviewWorkflowError("staff_handoff_required")

    def start(
        self,
        *,
        actor_id: UUID,
        ticket_id: UUID,
        ticket_version: int,
        kind: ReviewKind,
        draft: DraftReady | None = None,
    ) -> ReviewOutcome:
        """Checkpoint the exact proposal prepared for this ticket version."""
        if (kind == "response") != (draft is not None):
            raise ReviewWorkflowError("invalid_proposal")
        item = ReviewItem.model_validate(
            {
                "run_id": uuid4(),
                "ticket_id": ticket_id,
                "ticket_version": ticket_version,
                "kind": kind,
                "draft": draft.model_dump(mode="json", round_trip=True)
                if draft
                else None,
                "expires_at": self._clock() + timedelta(hours=24),
            }
        )
        with self._ticket(actor_id, ticket_id) as ticket:
            self._validate_ticket(ticket, item)
            self._graph.invoke(
                {"item_json": item.model_dump_json(round_trip=True)},
                self._config(item.run_id),
                durability="sync",
            )
            return self._outcome(*self._read(item.run_id, ticket_id))

    def get(self, *, actor_id: UUID, ticket_id: UUID, run_id: UUID) -> ReviewOutcome:
        with self._ticket(actor_id, ticket_id) as ticket:
            item, snapshot = self._read(run_id, ticket_id)
            self._validate_ticket(ticket, item)
            return self._outcome(item, snapshot)

    def resume(
        self,
        *,
        actor_id: UUID,
        ticket_id: UUID,
        run_id: UUID,
        decision: ReviewDecision,
    ) -> ReviewOutcome:
        decision = ReviewDecision.model_validate(decision.model_dump(round_trip=True))
        with self._ticket(actor_id, ticket_id) as ticket:
            item, snapshot = self._read(run_id, ticket_id)
            self._validate_ticket(ticket, item)
            outcome = self._outcome(item, snapshot)
            if outcome.phase != "pending":
                if outcome.decision == decision and outcome.reviewer_id == actor_id:
                    return outcome
                raise ReviewWorkflowError("review_already_decided")
            decided_at = self._clock()
            if decided_at >= item.expires_at:
                raise ReviewWorkflowError("review_expired")
            _validate_decision(item, decision)

            self._graph.invoke(
                Command(
                    resume={
                        "decision_json": decision.model_dump_json(round_trip=True),
                        "reviewer_id": str(actor_id),
                        "decided_at": decided_at.isoformat(),
                    }
                ),
                self._config(run_id),
                durability="sync",
            )
            return self._outcome(*self._read(run_id, ticket_id))
