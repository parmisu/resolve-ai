"""Durable human-review boundary for prepared ticket work."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from typing import Literal, NotRequired, TypedDict
from uuid import NAMESPACE_URL, UUID, uuid5

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, StateSnapshot, interrupt
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents.review_journal import ReviewJournal, ReviewOperation
from app.database import SessionLocal
from app.models import Customer, Ticket, User
from app.models.enums import TicketStatus
from app.retrieval.draft_schemas import DraftReady
from app.ticket_access import REVIEW_ROLES, ticket_scope

ReviewKind = Literal["response", "refund", "account_change", "security"]
ReviewAction = Literal["approve", "reject", "handoff"]
ReviewPhase = Literal["pending", "approved_for_delivery", "rejected", "handed_off"]


def review_run_id(ticket_id: UUID, ticket_version: int) -> UUID:
    return uuid5(
        NAMESPACE_URL, f"resolve-ai/ticket-review/{ticket_id}/{ticket_version}"
    )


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
        journal: ReviewJournal,
        session_factory: Callable[[], Session] = SessionLocal,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        graph = StateGraph(ReviewState)
        graph.add_node("human_review", _human_review)
        graph.add_edge(START, "human_review")
        graph.add_edge("human_review", END)
        self._graph = graph.compile(checkpointer=checkpointer)
        self._journal = journal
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
                # FOR NO KEY UPDATE serializes changes while allowing the audit
                # transaction to take the foreign key's KEY SHARE lock.
                .with_for_update(of=Ticket, key_share=True)
            )
            if ticket is None:
                raise ReviewWorkflowError("access_denied")
            yield ticket

    @staticmethod
    def _config(run_id: UUID) -> dict:
        return {"configurable": {"thread_id": f"ticket-review:{run_id}"}}

    def _load(
        self, run_id: UUID, ticket_id: UUID
    ) -> tuple[ReviewItem, StateSnapshot, ReviewOperation | None]:
        operation = self._journal.get(run_id)
        snapshot = self._graph.get_state(self._config(run_id))
        checkpoint_item = snapshot.values.get("item_json")
        item_json = operation.item_json if operation is not None else checkpoint_item
        if item_json is None:
            raise ReviewWorkflowError("review_not_found")
        item = ReviewItem.model_validate_json(item_json)
        if item.ticket_id != ticket_id or item.run_id != run_id:
            raise ReviewWorkflowError("review_not_found")
        if checkpoint_item is not None and checkpoint_item != item_json:
            raise ReviewWorkflowError("review_checkpoint_mismatch")
        return item, snapshot, operation

    def _reach_interrupt(
        self, item: ReviewItem, snapshot: StateSnapshot
    ) -> StateSnapshot:
        if snapshot.interrupts or "decision_json" in snapshot.values:
            return snapshot
        config = self._config(item.run_id)
        if "item_json" not in snapshot.values:
            self._graph.invoke(
                {"item_json": item.model_dump_json(round_trip=True)},
                config,
                durability="sync",
            )
        elif snapshot.next:
            # Resume scheduled graph work without supplying a human decision.
            self._graph.invoke(None, config, durability="sync")
        return self._graph.get_state(config)

    def _finish_decision(
        self,
        item: ReviewItem,
        snapshot: StateSnapshot,
        operation: ReviewOperation,
        actor_id: UUID,
    ) -> ReviewOutcome:
        if operation.reviewer_id != actor_id:
            raise ReviewWorkflowError("review_already_decided")
        if not snapshot.interrupts:
            return self._outcome(item, snapshot)
        if operation.decision_json is None or operation.decided_at is None:
            raise ReviewWorkflowError("review_incomplete")
        config = self._config(item.run_id)
        self._graph.invoke(
            Command(
                resume={
                    "decision_json": operation.decision_json,
                    "reviewer_id": str(operation.reviewer_id),
                    "decided_at": operation.decided_at.astimezone(
                        timezone.utc
                    ).isoformat(),
                }
            ),
            config,
            durability="sync",
        )
        return self._outcome(item, self._graph.get_state(config))

    @staticmethod
    def _outcome(item: ReviewItem, snapshot: StateSnapshot) -> ReviewOutcome:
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
                "run_id": review_run_id(ticket_id, ticket_version),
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
            self._journal.save_start(item.run_id, item.model_dump_json(round_trip=True))
            stored, snapshot, operation = self._load(item.run_id, ticket_id)
            if (item.kind, item.draft) != (stored.kind, stored.draft):
                raise ReviewWorkflowError("review_start_conflict")
            return self._recover(stored, snapshot, operation, actor_id)

    def get(self, *, actor_id: UUID, ticket_id: UUID, run_id: UUID) -> ReviewOutcome:
        with self._ticket(actor_id, ticket_id) as ticket:
            item, snapshot, _ = self._load(run_id, ticket_id)
            self._validate_ticket(ticket, item)
            return self._outcome(item, snapshot)

    def _recover(
        self,
        item: ReviewItem,
        snapshot: StateSnapshot,
        operation: ReviewOperation | None,
        actor_id: UUID,
    ) -> ReviewOutcome:
        snapshot = self._reach_interrupt(item, snapshot)
        if snapshot.interrupts and operation is not None and operation.decision_json:
            return self._finish_decision(item, snapshot, operation, actor_id)
        return self._outcome(item, snapshot)

    def recover(
        self, *, actor_id: UUID, ticket_id: UUID, run_id: UUID
    ) -> ReviewOutcome:
        """Restart scheduled work or finish the recorded decision for this review."""
        with self._ticket(actor_id, ticket_id) as ticket:
            item, snapshot, operation = self._load(run_id, ticket_id)
            self._validate_ticket(ticket, item)
            return self._recover(item, snapshot, operation, actor_id)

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
            item, snapshot, operation = self._load(run_id, ticket_id)
            self._validate_ticket(ticket, item)
            snapshot = self._reach_interrupt(item, snapshot)
            outcome = self._outcome(item, snapshot)
            if outcome.phase != "pending":
                if outcome.decision == decision and outcome.reviewer_id == actor_id:
                    return outcome
                raise ReviewWorkflowError("review_already_decided")

            if operation is not None and operation.decision_json is not None:
                if (
                    operation.reviewer_id != actor_id
                    or ReviewDecision.model_validate_json(operation.decision_json)
                    != decision
                ):
                    raise ReviewWorkflowError("review_already_decided")
                return self._finish_decision(item, snapshot, operation, actor_id)

            decided_at = self._clock()
            if decided_at >= item.expires_at:
                raise ReviewWorkflowError("review_expired")
            _validate_decision(item, decision)

            # Legacy checkpoints acquire a journal when their first decision arrives.
            if operation is None:
                self._journal.save_start(run_id, snapshot.values["item_json"])
            if not self._journal.save_decision(
                run_id,
                decision.model_dump_json(round_trip=True),
                actor_id,
                decided_at,
                ticket_id=item.ticket_id,
                ticket_version=item.ticket_version,
                review_kind=item.kind,
                decision_id=decision.decision_id,
                action=decision.action,
                draft_edited=decision.edited_draft is not None,
            ):
                raise ReviewWorkflowError("review_already_decided")
            recorded = self._journal.get(run_id)
            if recorded is None:
                raise ReviewWorkflowError("review_incomplete")
            return self._finish_decision(item, snapshot, recorded, actor_id)
