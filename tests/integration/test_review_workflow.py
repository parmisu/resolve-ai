import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import partial
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi import Response
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, select, text
from sqlalchemy.orm import sessionmaker

from app.agents import review_checkpoints, review_journal
from app.agents.review_workflow import ReviewDecision, ReviewWorkflowError
from app.api import tickets
from app.api.dependencies import get_current_user
from app.audit import AuditWriteError
from app.config import get_settings
from app.database import get_db
from app.main import app
from app.models import Customer, Ticket, TicketAuditEvent, User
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
            # Privileged cleanup for committed subprocess fixtures in resolve_ai_test.
            session.execute(
                text(
                    "ALTER TABLE ticket_audit_events DISABLE TRIGGER ticket_audit_append_only"
                )
            )
            session.execute(
                delete(TicketAuditEvent).where(
                    TicketAuditEvent.ticket_id.in_([ticket.id, other_ticket.id])
                )
            )
            session.execute(
                text(
                    "ALTER TABLE ticket_audit_events ENABLE TRIGGER ticket_audit_append_only"
                )
            )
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


def test_response_pauses_and_resumes_from_persisted_checkpoint(
    review_db, draft, monkeypatch
):
    open_workflow, sessions, staff_id, _, ticket_id, _ = review_db
    monkeypatch.setattr(tickets, "open_review_workflow", open_workflow)

    def review_status():
        with sessions() as session:
            return tickets.current_review_status(
                session.get(Ticket, ticket_id), session.get(User, staff_id)
            )

    assert review_status() == "not_started"
    with open_workflow() as workflow:
        pending = workflow.start(
            actor_id=staff_id,
            ticket_id=ticket_id,
            ticket_version=1,
            kind="response",
            draft=draft,
        )

    assert pending.phase == "pending"
    assert review_status() == "pending"
    assert pending.decision is None
    assert pending.reviewer_id is None
    assert pending.decided_at is None
    assert pending.approved_draft is None
    assert pending.item.draft == draft
    with sessions() as session:
        evidence = tickets.get_inbox_evidence(
            ticket_id, session, session.get(User, staff_id), Response()
        )
    assert evidence.source_status == "available"
    assert evidence.ticket_version == 1
    assert evidence.sources[0].source_id == "S1"
    assert evidence.sources[0].quote == draft.sources[0].quote
    assert evidence.sources[0].source_url == draft.sources[0].citation.source_url
    assert evidence.workflow_steps == evidence.tool_calls == []

    decision = decision_for(pending)
    identity = dict(actor_id=staff_id, ticket_id=ticket_id, run_id=pending.item.run_id)
    with open_workflow() as workflow:
        assert workflow.get(**identity) == pending
        approved = workflow.resume(**identity, decision=decision)
        assert approved.phase == "approved_for_delivery"
        assert approved.item.draft == draft

    assert review_status() == "approved_for_delivery"
    with open_workflow() as workflow:
        assert workflow.resume(**identity, decision=decision) == approved
        with pytest.raises(ReviewWorkflowError, match="review_already_decided"):
            workflow.resume(**identity, decision=decision_for(pending, "reject"))


@pytest.mark.parametrize(
    "kind,action,edited,expected",
    [
        ("response", "approve", False, "approved_for_delivery"),
        ("response", "approve", True, "approved_for_delivery"),
        ("response", "reject", False, "rejected"),
        ("security", "handoff", False, "handed_off"),
    ],
)
def test_staff_review_http_decisions(
    review_db, draft, monkeypatch, kind, action, edited, expected
):
    open_workflow, sessions, staff_id, customer_id, ticket_id, other_id = review_db
    monkeypatch.setattr(tickets, "open_review_workflow", open_workflow)
    with open_workflow() as workflow:
        pending = workflow.start(
            actor_id=staff_id,
            ticket_id=ticket_id,
            ticket_version=1,
            kind=kind,
            draft=draft if kind == "response" else None,
        )

    def db_override():
        with sessions() as session:
            yield session

    actor_id = staff_id

    def user_override():
        with sessions() as session:
            return session.get(User, actor_id)

    monkeypatch.setitem(app.dependency_overrides, get_db, db_override)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, user_override)
    path = f"/tickets/staff/inbox/{ticket_id}/review"
    payload = {
        "run_id": str(pending.item.run_id),
        "ticket_version": 1,
        "action": action,
        "decision_id": str(uuid4()),
        "reviewed_content_sha256": pending.item.content_sha256,
    }
    if edited:
        payload["edited_paragraphs"] = [
            {
                "text": "Open the project page and select New project.",
                "source_ids": ["S1"],
            }
        ]
    with TestClient(app) as client:
        state = client.get(path)
        assert state.status_code == 200
        assert state.json()["status"] == "pending"
        assert state.json()["content_sha256"] == pending.item.content_sha256
        assert ("approve" in state.json()["allowed_actions"]) == (kind == "response")

        if kind != "response":
            denied = client.post(
                path + "/decisions", json={**payload, "action": "approve"}
            )
            assert denied.status_code == 409
        if edited:
            invalid = client.post(
                path + "/decisions",
                json={
                    **payload,
                    "edited_paragraphs": [
                        {"text": "Unknown reference", "source_ids": ["S2"]}
                    ],
                },
            )
            assert invalid.status_code == 422

        actor_id = customer_id
        assert client.post(path + "/decisions", json=payload).status_code == 403
        actor_id = staff_id
        assert (
            client.post(
                f"/tickets/staff/inbox/{other_id}/review/decisions", json=payload
            ).status_code
            == 404
        )
        assert (
            client.post(
                path + "/decisions", json={**payload, "ticket_version": 2}
            ).status_code
            == 409
        )

        saved = client.post(path + "/decisions", json=payload)
        assert saved.status_code == 200
        assert saved.headers["cache-control"] == "no-store"
        body = saved.json()
        assert body["status"] == expected
        assert body["decision_id"] == payload["decision_id"]
        assert body["reviewer_id"] == str(staff_id)
        assert body["decided_at"]
        assert body["allowed_actions"] == []
        assert client.get(path).json() == body
        assert client.post(path + "/decisions", json=payload).json() == body
        assert (
            client.post(
                path + "/decisions", json={**payload, "decision_id": str(uuid4())}
            ).status_code
            == 409
        )

    if edited:
        assert body["approved_paragraphs"] == payload["edited_paragraphs"]
        assert body["original_paragraphs"][0]["text"] == draft.paragraphs[0].text
        with open_workflow() as workflow:
            saved = workflow.get(
                actor_id=staff_id, ticket_id=ticket_id, run_id=pending.item.run_id
            )
        assert saved.approved_draft.sources == draft.sources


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
    open_workflow, session_factory, staff_id, _, ticket_id, _ = review_db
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

    with session_factory() as session:
        event = session.scalars(
            select(TicketAuditEvent).where(TicketAuditEvent.ticket_id == ticket_id)
        ).one()
        assert event.run_id == pending.item.run_id
        assert event.event_type == "review_decision"
        assert event.details == {
            "decision_id": str(decision.decision_id),
            "reviewer_id": str(staff_id),
            "ticket_version": 1,
            "review_kind": "response",
            "action": "approve",
            "decided_at": approved.decided_at.isoformat(),
            "draft_edited": True,
        }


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


@pytest.mark.parametrize("revocation", ["unassigned", "deactivated"])
def test_reviewer_loses_pending_review_after_access_revocation(
    review_db, draft, revocation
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
        with session_factory.begin() as session:
            if revocation == "unassigned":
                session.get(Ticket, ticket_id).assigned_agent_id = None
            else:
                session.get(User, staff_id).is_active = False
        with pytest.raises(ReviewWorkflowError, match="access_denied"):
            workflow.get(**identity)
        with pytest.raises(ReviewWorkflowError, match="access_denied"):
            workflow.resume(**identity, decision=decision_for(pending))
        assert workflow._journal.get(pending.item.run_id).decision_json is None

    with session_factory() as session:
        assert (
            session.scalar(
                select(TicketAuditEvent).where(
                    TicketAuditEvent.run_id == pending.item.run_id
                )
            )
            is None
        )


def crash_review_process(stage, *, staff_id, ticket_id, **payload):
    script = """
import json
import os
import sys
from uuid import UUID

from app.agents import review_checkpoints, review_workflow
from langgraph.checkpoint.postgres import PostgresSaver
from app.agents.review_workflow import ReviewDecision
from app.retrieval.draft_schemas import DraftReady

data = json.load(sys.stdin)
review_checkpoints.CHECKPOINT_SCHEMA = data["schema"]
stage = data["stage"]
identity = {
    "actor_id": UUID(data["staff_id"]),
    "ticket_id": UUID(data["ticket_id"]),
}

if stage == "start_during_graph":
    def stop_in_node(state):
        os._exit(79)
    review_workflow._human_review = stop_in_node

if stage == "resume_after_node_write":
    put_writes = PostgresSaver.put_writes
    def stop_after_node_write(self, config, writes, task_id, task_path=""):
        put_writes(self, config, writes, task_id, task_path)
        if any(channel == "decision_json" for channel, _ in writes):
            os._exit(79)
    PostgresSaver.put_writes = stop_after_node_write

with review_checkpoints.open_review_workflow() as workflow:
    invoke = workflow._graph.invoke
    if stage not in {"start_during_graph", "resume_after_node_write"}:
        def interrupt_process(*args, **kwargs):
            if stage == "resume_after_checkpoint":
                invoke(*args, **kwargs)
            os._exit(79)
        workflow._graph.invoke = interrupt_process

    if stage.startswith("start"):
        workflow.start(
            **identity,
            ticket_version=1,
            kind="response",
            draft=DraftReady.model_validate(data["draft"]),
        )
    else:
        workflow.resume(
            **identity,
            run_id=UUID(data["run_id"]),
            decision=ReviewDecision.model_validate(data["decision"]),
        )
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        input=json.dumps(
            {
                "stage": stage,
                "schema": review_checkpoints.CHECKPOINT_SCHEMA,
                "staff_id": str(staff_id),
                "ticket_id": str(ticket_id),
                **payload,
            }
        ),
        env={**os.environ, "POSTGRES_DB": "resolve_ai_test"},
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 79, result.stderr


@pytest.mark.parametrize("stage", ["start_after_journal", "start_during_graph"])
def test_start_recovers_after_process_exit_without_creating_another_run(
    review_db, draft, stage
):
    open_workflow, _, staff_id, _, ticket_id, _ = review_db
    crash_review_process(
        stage,
        staff_id=staff_id,
        ticket_id=ticket_id,
        draft=draft.model_dump(mode="json", round_trip=True),
    )

    with open_workflow() as workflow:
        request = dict(
            actor_id=staff_id,
            ticket_id=ticket_id,
            ticket_version=1,
            kind="response",
            draft=draft,
        )
        restored = workflow.start(**request)
        assert restored.phase == "pending"
        assert restored.item.draft == draft
        history = list(
            workflow._graph.get_state_history(workflow._config(restored.item.run_id))
        )
        assert workflow.start(**request) == restored
        assert (
            list(
                workflow._graph.get_state_history(
                    workflow._config(restored.item.run_id)
                )
            )
            == history
        )
        edited = draft.model_copy(
            update={
                "paragraphs": (
                    DraftParagraph(text="Different draft.", source_ids=("S1",)),
                )
            }
        )
        with pytest.raises(ReviewWorkflowError, match="review_start_conflict"):
            workflow.start(**{**request, "draft": edited})


@pytest.mark.parametrize(
    "stage",
    ["resume_after_journal", "resume_after_node_write", "resume_after_checkpoint"],
)
def test_accepted_decision_recovers_after_process_exit_without_reprocessing(
    review_db, draft, stage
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
    decision = decision_for(pending)
    crash_review_process(
        stage,
        staff_id=staff_id,
        ticket_id=ticket_id,
        run_id=str(pending.item.run_id),
        decision=decision.model_dump(mode="json", round_trip=True),
    )
    identity = dict(actor_id=staff_id, ticket_id=ticket_id, run_id=pending.item.run_id)
    with open_workflow() as workflow:
        recorded = workflow._journal.get(pending.item.run_id)
        assert recorded.decided_at is not None
        with pytest.raises(ReviewWorkflowError, match="review_already_decided"):
            workflow.resume(**identity, decision=decision_for(pending, "reject"))

        restored = workflow.recover(**identity)
        assert restored.phase == "approved_for_delivery"
        assert restored.decision == decision
        assert restored.decided_at == recorded.decided_at
        history = list(
            workflow._graph.get_state_history(workflow._config(pending.item.run_id))
        )
        assert workflow.resume(**identity, decision=decision) == restored
        assert workflow.recover(**identity) == restored
        assert (
            list(
                workflow._graph.get_state_history(workflow._config(pending.item.run_id))
            )
            == history
        )

    with session_factory() as session:
        event = session.scalars(
            select(TicketAuditEvent).where(
                TicketAuditEvent.run_id == pending.item.run_id
            )
        ).one()
        assert event.details["decision_id"] == str(decision.decision_id)
        assert event.details["decided_at"] == restored.decided_at.isoformat()


def test_audit_failure_rolls_back_decision_receipt(review_db, draft, monkeypatch):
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
        decision = decision_for(pending, "reject")

        def fail_audit(*args, **kwargs):
            raise AuditWriteError("test audit failure")

        with monkeypatch.context() as patch:
            patch.setattr(review_journal, "record_review_decision", fail_audit)
            with pytest.raises(AuditWriteError):
                workflow.resume(**identity, decision=decision)
        assert workflow.recover(**identity) == pending

        outcome = workflow.resume(**identity, decision=decision)
        assert outcome.phase == "rejected"

    with session_factory() as session:
        event = session.scalars(
            select(TicketAuditEvent).where(
                TicketAuditEvent.run_id == pending.item.run_id
            )
        ).one()
        assert event.details["action"] == "reject"


@pytest.mark.parametrize(
    "same_decision", [True, False], ids=["retry", "second-approval"]
)
def test_concurrent_approvals_persist_one_decision_and_audit_event(
    review_db, draft, same_decision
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

    identity = dict(actor_id=staff_id, ticket_id=ticket_id, run_id=pending.item.run_id)
    first = decision_for(pending)
    second = first if same_decision else decision_for(pending)
    ready = Barrier(2)

    def submit(decision):
        with open_workflow() as workflow:
            ready.wait(timeout=5)
            try:
                return workflow.resume(**identity, decision=decision)
            except ReviewWorkflowError as error:
                return error.code

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(submit, [first, second]))

    with open_workflow() as workflow:
        approved = workflow.get(**identity)
    assert approved.phase == "approved_for_delivery"
    assert approved.approved_draft == draft
    assert approved.decision in (first, second)
    if same_decision:
        assert outcomes == [approved, approved]
    else:
        assert outcomes.count(approved) == 1
        assert outcomes.count("review_already_decided") == 1

    with session_factory() as session:
        event = session.scalars(
            select(TicketAuditEvent).where(
                TicketAuditEvent.run_id == pending.item.run_id
            )
        ).one()
    assert event.details["action"] == "approve"
    assert event.details["decision_id"] == str(approved.decision.decision_id)
    assert event.details["decided_at"] == approved.decided_at.isoformat()
