from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import partial
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, delete, text
from sqlalchemy.orm import sessionmaker

from app.agents import review_checkpoints
from app.agents.review_workflow import ReviewDecision, ReviewWorkflowError
from app.config import get_settings
from app.models import Customer, Ticket, User
from app.models.enums import UserRole
from app.retrieval.draft_schemas import DraftParagraph, DraftReady, DraftSource
from app.retrieval.schemas import Citation


@pytest.fixture
def review_db(monkeypatch):
    settings = get_settings().model_copy(update={"postgres_db": "resolve_ai_test"})
    engine = create_engine(settings.database_url)
    session_factory = sessionmaker(engine, expire_on_commit=False)
    schema = f"review_test_{uuid4().hex}"
    monkeypatch.setattr(review_checkpoints, "CHECKPOINT_SCHEMA", schema)
    monkeypatch.setattr(review_checkpoints, "get_settings", lambda: settings)

    with session_factory.begin() as session:
        staff = User(auth_subject=f"test:{uuid4()}", role=UserRole.SUPPORT_AGENT)
        requester = User(auth_subject=f"test:{uuid4()}", role=UserRole.CUSTOMER)
        session.add_all([staff, requester])
        session.flush()
        customer = Customer(
            user_id=requester.id,
            display_name="Review test",
            email=f"{uuid4()}@example.com",
        )
        session.add(customer)
        session.flush()
        ticket = Ticket(
            customer_id=customer.id,
            assigned_agent_id=staff.id,
            message="How do I make a project?",
        )
        other_ticket = Ticket(customer_id=customer.id, message="Other issue")
        session.add_all([ticket, other_ticket])
        session.flush()

    try:
        review_checkpoints.setup_review_checkpoints()
        yield (
            partial(
                review_checkpoints.open_review_workflow, session_factory=session_factory
            ),
            session_factory,
            staff.id,
            requester.id,
            ticket.id,
            other_ticket.id,
        )
    finally:
        with session_factory.begin() as session:
            session.execute(delete(Ticket).where(Ticket.customer_id == customer.id))
            session.execute(delete(Customer).where(Customer.id == customer.id))
            session.execute(delete(User).where(User.id.in_([staff.id, requester.id])))
            session.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        engine.dispose()


@pytest.fixture
def draft():
    quote = "Select New project on the project page."
    return DraftReady(
        paragraphs=(DraftParagraph(text=quote, source_ids=("S1",)),),
        sources=(
            DraftSource(
                source_id="S1",
                quote=quote,
                citation=Citation(
                    document_id="TF-PRD-001",
                    title="Product Guide",
                    document_version="1.0.0",
                    source_path="data/knowledge_base/product-guide.md",
                    source_commit="a" * 40,
                    document_sha256="b" * 64,
                    section_path=("Product Guide", "Create a project"),
                    section_anchor="heading-0002",
                    chunk_id="c" * 64,
                    chunk_sha256="d" * 64,
                    body_char_start=0,
                    body_char_end=len(quote),
                    ingestion_run_id=uuid4(),
                    ingested_at=datetime.now(timezone.utc),
                ),
            ),
        ),
    )


def decision_for(pending, action="approve"):
    return ReviewDecision(
        decision_id=uuid4(),
        action=action,
        reviewed_content_sha256=pending.item.content_sha256,
    )


def test_response_pauses_and_resumes_from_persisted_checkpoint(review_db, draft):
    open_workflow, _, staff_id, _, ticket_id, _ = review_db
    with open_workflow() as workflow:
        pending = workflow.start(
            actor_id=staff_id,
            ticket_id=ticket_id,
            ticket_version=1,
            kind="response",
            draft=draft,
        )

    assert pending.phase == "pending"
    assert pending.decision is None
    assert pending.reviewer_id is None
    assert pending.decided_at is None
    assert pending.approved_draft is None
    assert pending.item.draft == draft
    decision = decision_for(pending)
    identity = dict(actor_id=staff_id, ticket_id=ticket_id, run_id=pending.item.run_id)
    with open_workflow() as workflow:
        assert workflow.get(**identity) == pending
        approved = workflow.resume(**identity, decision=decision)
        assert approved.phase == "approved_for_delivery"
        assert approved.item.draft == draft

    with open_workflow() as workflow:
        assert workflow.resume(**identity, decision=decision) == approved
        with pytest.raises(ReviewWorkflowError, match="review_already_decided"):
            workflow.resume(**identity, decision=decision_for(pending, "reject"))


@pytest.mark.parametrize("kind", ["refund", "account_change", "security"])
def test_consequential_request_pauses_and_only_staff_handoff_proceeds(review_db, kind):
    open_workflow, session_factory, staff_id, _, ticket_id, _ = review_db
    with open_workflow() as workflow:
        pending = workflow.start(
            actor_id=staff_id,
            ticket_id=ticket_id,
            ticket_version=1,
            kind=kind,
        )
        assert pending.phase == "pending"
        identity = dict(
            actor_id=staff_id, ticket_id=ticket_id, run_id=pending.item.run_id
        )

        with pytest.raises(ReviewWorkflowError, match="staff_handoff_required"):
            workflow.resume(**identity, decision=decision_for(pending))

    with open_workflow() as workflow:
        assert workflow.get(**identity) == pending
        result = workflow.resume(**identity, decision=decision_for(pending, "handoff"))
        assert result.phase == "handed_off"
        assert result.reviewer_id == staff_id
        assert result.decided_at is not None
        assert result.approved_draft is None
    with session_factory() as session:
        assert session.get(Ticket, ticket_id).version == 1


def test_review_blocks_unauthorized_cross_ticket_and_stale_decisions(review_db, draft):
    open_workflow, session_factory, staff_id, requester_id, ticket_id, other_id = (
        review_db
    )
    with open_workflow() as workflow:
        pending = workflow.start(
            actor_id=staff_id,
            ticket_id=ticket_id,
            ticket_version=1,
            kind="response",
            draft=draft,
        )
        decision = decision_for(pending)
        identity = dict(ticket_id=ticket_id, run_id=pending.item.run_id)
        with pytest.raises(ReviewWorkflowError, match="access_denied"):
            workflow.resume(actor_id=requester_id, **identity, decision=decision)
        with pytest.raises(ReviewWorkflowError, match="access_denied"):
            workflow.get(
                actor_id=staff_id, ticket_id=other_id, run_id=pending.item.run_id
            )
        wrong_digest = decision.model_copy(update={"reviewed_content_sha256": "0" * 64})
        with pytest.raises(ReviewWorkflowError, match="content_mismatch"):
            workflow.resume(actor_id=staff_id, **identity, decision=wrong_digest)
        assert workflow.get(actor_id=staff_id, **identity) == pending

        with session_factory.begin() as session:
            session.get(Ticket, ticket_id).message = "Different question after review."
        with pytest.raises(ReviewWorkflowError, match="stale_ticket"):
            workflow.resume(actor_id=staff_id, **identity, decision=decision)


def test_approved_checkpoint_cannot_be_read_as_current_after_ticket_edit(
    review_db, draft
):
    open_workflow, session_factory, staff_id, _, ticket_id, _ = review_db
    with open_workflow() as workflow:
        pending = workflow.start(
            actor_id=staff_id,
            ticket_id=ticket_id,
            ticket_version=1,
            kind="response",
            draft=draft,
        )
        identity = dict(
            actor_id=staff_id, ticket_id=ticket_id, run_id=pending.item.run_id
        )
        assert (
            workflow.resume(**identity, decision=decision_for(pending)).phase
            == "approved_for_delivery"
        )

    with session_factory.begin() as session:
        session.get(Ticket, ticket_id).message = "Revised support question."
    with open_workflow() as workflow:
        with pytest.raises(ReviewWorkflowError, match="stale_ticket"):
            workflow.get(**identity)


def test_concurrent_review_decisions_commit_only_one_outcome(review_db, draft):
    open_workflow, _, staff_id, _, ticket_id, _ = review_db
    with open_workflow() as workflow:
        pending = workflow.start(
            actor_id=staff_id,
            ticket_id=ticket_id,
            ticket_version=1,
            kind="response",
            draft=draft,
        )

    identity = dict(actor_id=staff_id, ticket_id=ticket_id, run_id=pending.item.run_id)
    ready = Barrier(2)

    def submit(action):
        with open_workflow() as workflow:
            ready.wait(timeout=5)
            try:
                return workflow.resume(
                    **identity, decision=decision_for(pending, action)
                )
            except ReviewWorkflowError as error:
                return error.code

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(submit, ["approve", "reject"]))

    assert outcomes.count("review_already_decided") == 1
    winner = next(
        outcome for outcome in outcomes if outcome != "review_already_decided"
    )
    assert winner.phase in {"approved_for_delivery", "rejected"}
    with open_workflow() as workflow:
        assert workflow.get(**identity) == winner


def test_edited_approval_and_server_metadata_survive_reconnect(review_db, draft):
    open_workflow, _, staff_id, _, ticket_id, _ = review_db
    edited = draft.model_copy(
        update={
            "paragraphs": (
                DraftParagraph(
                    text="On your project page, select New project.",
                    source_ids=("S1",),
                ),
            ),
        }
    )
    with open_workflow() as workflow:
        pending = workflow.start(
            actor_id=staff_id,
            ticket_id=ticket_id,
            ticket_version=1,
            kind="response",
            draft=draft,
        )
        identity = dict(
            actor_id=staff_id, ticket_id=ticket_id, run_id=pending.item.run_id
        )
        decision = decision_for(pending).model_copy(update={"edited_draft": edited})
        before = datetime.now(timezone.utc)
        approved = workflow.resume(**identity, decision=decision)
        after = datetime.now(timezone.utc)

    assert approved.item.draft == draft
    assert approved.decision == decision
    assert approved.approved_draft == edited
    assert approved.reviewer_id == staff_id
    assert before <= approved.decided_at <= after

    with open_workflow() as workflow:
        restored = workflow.get(**identity)
        assert restored == approved
        assert restored.approved_draft == edited
        assert workflow.resume(**identity, decision=decision) == approved
        changed = decision.model_copy(update={"edited_draft": draft})
        with pytest.raises(ReviewWorkflowError, match="review_already_decided"):
            workflow.resume(**identity, decision=changed)


def test_draft_edit_with_changed_source_leaves_review_pending(review_db, draft):
    open_workflow, _, staff_id, _, ticket_id, _ = review_db
    changed_source = draft.sources[0].model_copy(update={"quote": "Changed evidence."})
    edited = draft.model_copy(update={"sources": (changed_source,)})
    with open_workflow() as workflow:
        pending = workflow.start(
            actor_id=staff_id,
            ticket_id=ticket_id,
            ticket_version=1,
            kind="response",
            draft=draft,
        )
        identity = dict(
            actor_id=staff_id, ticket_id=ticket_id, run_id=pending.item.run_id
        )
        decision = decision_for(pending).model_copy(update={"edited_draft": edited})
        with pytest.raises(ReviewWorkflowError, match="invalid_draft_edit"):
            workflow.resume(**identity, decision=decision)
        assert workflow.get(**identity) == pending
        rejected = workflow.resume(**identity, decision=decision_for(pending, "reject"))
        assert rejected.phase == "rejected"
        assert rejected.reviewer_id == staff_id
        assert rejected.decided_at is not None
        assert rejected.approved_draft is None


def test_reviewer_loses_pending_review_after_unassignment(review_db, draft):
    open_workflow, session_factory, staff_id, _, ticket_id, _ = review_db
    with open_workflow() as workflow:
        pending = workflow.start(
            actor_id=staff_id,
            ticket_id=ticket_id,
            ticket_version=1,
            kind="response",
            draft=draft,
        )
        identity = dict(
            actor_id=staff_id, ticket_id=ticket_id, run_id=pending.item.run_id
        )
        with session_factory.begin() as session:
            session.get(Ticket, ticket_id).assigned_agent_id = None
        with pytest.raises(ReviewWorkflowError, match="access_denied"):
            workflow.get(**identity)
        with pytest.raises(ReviewWorkflowError, match="access_denied"):
            workflow.resume(**identity, decision=decision_for(pending))
