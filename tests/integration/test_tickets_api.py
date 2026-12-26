from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from app import audit
from app.agents.classification_policy import ClassificationContext
from app.agents.classification_schemas import (
    ClassificationRequest,
    ClassificationResult,
)
from app.agents.tool_recovery import ResilientPolicyToolRouter
from app.agents.tool_routing import ToolRoutingContext
from app.api import dependencies, tickets
from app.config import get_settings
from app.database import get_db
from app.main import app
from app.models import Customer, Ticket, TicketAuditEvent, User
from app.models.enums import TicketCategory, TicketPriority, TicketStatus, UserRole
from app.retrieval.schemas import RetrievalEmpty


@pytest.fixture
def api(monkeypatch):
    settings = get_settings()
    test_url = settings.database_url.set(database="resolve_ai_test")
    test_engine = create_engine(test_url, pool_pre_ping=True)

    test_settings = settings.model_copy(
        update={
            "app_env": "development",
            "dev_api_tokens": {
                "test:alex": SecretStr("test-alex-token"),
                "test:sam": SecretStr("test-sam-token"),
                "test:staff": SecretStr("test-staff-token"),
                "test:admin": SecretStr("test-admin-token"),
            },
        }
    )
    monkeypatch.setattr(dependencies, "get_settings", lambda: test_settings)

    with test_engine.connect() as connection:
        transaction = connection.begin()
        session = Session(
            bind=connection,
            join_transaction_mode="create_savepoint",
            expire_on_commit=False,
        )

        def override_db():
            yield session

        previous_overrides = app.dependency_overrides.copy()
        app.dependency_overrides[get_db] = override_db

        try:
            users = {}
            for name, role in [
                ("alex", UserRole.CUSTOMER),
                ("sam", UserRole.CUSTOMER),
                ("staff", UserRole.SUPPORT_AGENT),
                ("admin", UserRole.ADMINISTRATOR),
            ]:
                user = User(auth_subject=f"test:{name}", role=role)
                session.add(user)
                users[name] = user

            session.flush()

            customers = {}
            for name in ("alex", "sam"):
                customer = Customer(
                    user_id=users[name].id,
                    display_name=name.title(),
                    email=f"{name}@example.com",
                )
                session.add(customer)
                customers[name] = customer

            session.flush()

            open_ticket = Ticket(
                customer_id=customers["alex"].id,
                assigned_agent_id=users["staff"].id,
                message="How do I invite a teammate?",
            )
            resolved_ticket = Ticket(
                customer_id=customers["alex"].id,
                assigned_agent_id=users["staff"].id,
                message="The loading issue has been resolved.",
                status=TicketStatus.RESOLVED,
                resolved_at=datetime.now(timezone.utc),
            )
            other_ticket = Ticket(
                customer_id=customers["sam"].id,
                message="Which plan am I using?",
            )
            session.add_all([open_ticket, resolved_ticket, other_ticket])
            session.commit()

            with TestClient(app) as client:
                yield {
                    "client": client,
                    "session": session,
                    "users": users,
                    "customers": customers,
                    "open": str(open_ticket.id),
                    "resolved": str(resolved_ticket.id),
                    "other": str(other_ticket.id),
                }
        finally:
            app.dependency_overrides.clear()
            app.dependency_overrides.update(previous_overrides)
            session.close()
            transaction.rollback()

    test_engine.dispose()


def headers(name="alex"):
    return {"Authorization": f"Bearer test-{name}-token"}


@pytest.mark.parametrize(
    "auth",
    [{}, {"Authorization": "Bearer invalid-test-token"}],
)
def test_authentication_required(api, auth):
    response = api["client"].get("/tickets", headers=auth)
    assert response.status_code == 401


def test_inactive_user_is_rejected(api):
    api["users"]["alex"].is_active = False
    api["session"].commit()

    response = api["client"].get("/tickets", headers=headers())
    assert response.status_code == 401


def test_create_ticket_uses_authenticated_customer(api):
    response = api["client"].post(
        "/tickets",
        headers=headers(),
        json={"message": "  How do I create a project?  "},
    )
    assert response.status_code == 201
    body = response.json()
    assert body["message"] == "How do I create a project?"
    assert body["status"] == "open"
    assert body["version"] == 1

    ticket = api["session"].scalar(
        select(Ticket).where(Ticket.message == body["message"])
    )
    assert ticket.customer_id == api["customers"]["alex"].id


@pytest.mark.parametrize(
    "payload",
    [
        {"message": "   "},
        {"message": "Hello", "customer_id": str(uuid4())},
        {"message": "Hello", "status": "closed"},
    ],
)
def test_invalid_create_requests_are_rejected(api, payload):
    response = api["client"].post("/tickets", headers=headers(), json=payload)
    assert response.status_code == 422


def test_customer_list_is_scoped(api):
    response = api["client"].get("/tickets", headers=headers())
    assert response.status_code == 200
    ids = {ticket["id"] for ticket in response.json()}
    assert ids == {api["open"], api["resolved"]}


def test_filters_and_pagination(api):
    response = api["client"].get(
        "/tickets",
        headers=headers(),
        params={"status": "resolved", "limit": 1, "offset": 0},
    )
    assert response.status_code == 200
    assert [item["id"] for item in response.json()] == [api["resolved"]]

    response = api["client"].get(
        "/tickets",
        headers=headers(),
        params={"status": "resolved", "limit": 1, "offset": 1},
    )
    assert response.json() == []


@pytest.mark.parametrize(
    "params",
    [{"limit": 0}, {"offset": -1}, {"status": "not-a-status"}],
)
def test_invalid_list_parameters(api, params):
    response = api["client"].get("/tickets", headers=headers(), params=params)
    assert response.status_code == 422


@pytest.mark.parametrize("name,code", [(None, 401), ("alex", 403)])
def test_inbox_requires_staff(api, name, code):
    response = api["client"].get(
        "/tickets/staff/inbox", headers=headers(name) if name else {}
    )
    assert response.status_code == code


def test_inbox_search_matches_message_and_id_within_staff_scope(api):
    def inbox(name, **params):
        response = api["client"].get(
            "/tickets/staff/inbox", headers=headers(name), params=params
        )
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        return [item["id"] for item in response.json()["items"]]

    assert inbox("staff", q="  INVITE A TEAMMATE ") == [api["open"]]
    assert inbox("staff", q=api["resolved"][:8].upper()) == [api["resolved"]]
    assert inbox("staff", q="Which plan") == []
    assert inbox("staff", q=api["other"]) == []
    assert inbox("admin", q="Which plan") == [api["other"]]
    assert inbox("admin", q="%") == []

    ticket = api["session"].get(Ticket, UUID(api["open"]))
    ticket.message = "Progress stops at 80%."
    api["session"].commit()
    assert inbox("staff", q="80%") == [api["open"]]


def test_inbox_combines_filters_before_pagination(api):
    for ticket_id in (api["open"], api["other"]):
        ticket = api["session"].get(Ticket, UUID(ticket_id))
        ticket.category = TicketCategory.PRODUCT_GUIDANCE
        ticket.priority = TicketPriority.URGENT
        ticket.message = "Question about workspace settings"
    api["session"].commit()

    params = {
        "q": "workspace",
        "category": "product_guidance",
        "priority": "urgent",
        "status": "open",
        "limit": 1,
    }
    pages = []
    for offset in (0, 1, 2):
        response = api["client"].get(
            "/tickets/staff/inbox",
            headers=headers("admin"),
            params={**params, "offset": offset},
        )
        assert response.status_code == 200
        pages.append(response.json())

    assert pages[0]["has_more"] is True
    assert pages[1]["has_more"] is False
    assert pages[2] == {"items": [], "has_more": False}
    items = [page["items"][0] for page in pages[:2]]
    assert {item["id"] for item in items} == {api["open"], api["other"]}
    assert [(item["created_at"], item["id"]) for item in items] == sorted(
        [(item["created_at"], item["id"]) for item in items], reverse=True
    )
    for item in items:
        assert item["priority"] == "urgent"
        assert item["category"] == "product_guidance"
        assert "escalation_reason" not in item
        assert "customer_id" not in item


@pytest.mark.parametrize(
    "params",
    [{"q": "a" * 201}, {"priority": "unknown"}, {"limit": 0}, {"offset": -1}],
)
def test_inbox_validates_parameters(api, params):
    response = api["client"].get(
        "/tickets/staff/inbox", headers=headers("staff"), params=params
    )
    assert response.status_code == 422


@pytest.mark.parametrize(
    "name,target,expected",
    [(None, "open", 401), ("alex", "open", 403), ("staff", "other", 404)],
)
def test_inbox_detail_requires_ticket_scoped_staff(api, name, target, expected):
    response = api["client"].get(
        f"/tickets/staff/inbox/{api[target]}", headers=headers(name) if name else {}
    )
    assert response.status_code == expected


@pytest.mark.parametrize(
    "name,target,expected",
    [(None, "open", 401), ("alex", "open", 403), ("staff", "other", 404)],
)
def test_inbox_evidence_requires_ticket_scoped_staff(api, name, target, expected):
    response = api["client"].get(
        f"/tickets/staff/inbox/{api[target]}/evidence",
        headers=headers(name) if name else {},
    )
    assert response.status_code == expected


def test_inbox_evidence_projects_only_safe_activity(api, monkeypatch):
    monkeypatch.setattr(
        tickets, "current_review", lambda ticket, user: (None, "unavailable")
    )
    run_id = uuid4()
    at = datetime.now(timezone.utc)
    rows = [
        ("started", "router_transition", {"route": "knowledge", "to_state": "running"}),
        (
            "attempt:1:started",
            "tool_attempt_started",
            {"attempt": 1, "tool": "retrieval"},
        ),
        (
            "attempt:1:finished",
            "tool_attempt_finished",
            {
                "attempt": 1,
                "tool": "retrieval",
                "outcome": "error",
                "duration_ms": 12,
                "error_code": "dependency_timeout",
                "retryable": True,
                "source_code": "internal diagnostic",
            },
        ),
        (
            "attempt:2:started",
            "tool_attempt_started",
            {"attempt": 2, "tool": "retrieval"},
        ),
        (
            "finished",
            "router_transition",
            {
                "route": "knowledge",
                "to_state": "failed",
                "reason": "tool_failed",
                "fallback_route": "human_review",
                "actor_id": "private identifier",
            },
        ),
    ]
    for index, (key, kind, details) in enumerate(rows):
        api["session"].add(
            TicketAuditEvent(
                ticket_id=UUID(api["open"]),
                run_id=run_id,
                event_key=key,
                event_type=kind,
                recorded_at=at + timedelta(seconds=index),
                details=details,
            )
        )
    api["session"].add(
        TicketAuditEvent(
            ticket_id=UUID(api["other"]),
            run_id=uuid4(),
            event_key="started",
            event_type="router_transition",
            details={"route": "knowledge", "to_state": "running"},
        )
    )
    api["session"].commit()

    response = api["client"].get(
        f"/tickets/staff/inbox/{api['open']}/evidence", headers=headers("staff")
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["source_status"] == "unavailable"
    assert body["sources"] == []
    assert [step["status"] for step in body["workflow_steps"]] == ["failed", "running"]
    assert body["workflow_steps"][0]["fallback"] == "human_review"
    assert "actor_id" not in body["workflow_steps"][0]
    assert [(call["attempt"], call["outcome"]) for call in body["tool_calls"]] == [
        (2, "started"),
        (1, "error"),
    ]
    assert body["tool_calls"][1]["error_code"] == "dependency_timeout"
    assert body["tool_calls"][1]["retryable"] is True
    assert "source_code" not in body["tool_calls"][1]


@pytest.mark.parametrize("name,expected", [(None, 401), ("alex", 403)])
def test_inbox_analytics_requires_staff(api, name, expected):
    response = api["client"].get(
        "/tickets/staff/inbox/analytics", headers=headers(name) if name else {}
    )
    assert response.status_code == expected


def test_inbox_analytics_uses_scoped_tickets_and_recorded_suggestion_outcomes(api):
    cases = [
        ("open", "response", "approve", 60),
        ("open", "response", "approve", 600),
        ("open", "response", "reject", 700),
        ("open", "security", "handoff", 750),
        ("open", None, "reject", 800),
        ("resolved", "response", "handoff", 150),
        ("resolved", "response", "approve", 180),
        ("other", "response", "reject", 500),
    ]
    for target, kind, action, seconds in cases:
        ticket = api["session"].get(Ticket, UUID(api[target]))
        details = {"action": action}
        if kind:
            details["review_kind"] = kind
        api["session"].add(
            TicketAuditEvent(
                ticket_id=ticket.id,
                run_id=uuid4(),
                event_key="decision:accepted",
                event_type="review_decision",
                recorded_at=ticket.created_at + timedelta(seconds=seconds),
                details=details,
            )
        )
    api["session"].commit()
    path = "/tickets/staff/inbox/analytics"
    response = api["client"].get(path, headers=headers("staff"))
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    metrics = response.json()
    assert metrics["total_tickets"] == 2
    assert {row["status"]: row["count"] for row in metrics["status_mix"]} == {
        status.value: 1 if status in (TicketStatus.OPEN, TicketStatus.RESOLVED) else 0
        for status in TicketStatus
    }
    assert metrics["average_first_response_seconds"] is None
    assert metrics["tickets_with_approval"] == 2
    assert metrics["average_first_approval_seconds"] == pytest.approx(120)
    assert metrics["accepted_suggestions"] == 3
    assert metrics["reviewed_suggestions"] == 5
    assert metrics["suggestion_acceptance_rate"] == pytest.approx(0.6)
    assert metrics["unclassified_review_decisions"] == 1

    admin = api["client"].get(path, headers=headers("admin")).json()
    assert admin["total_tickets"] == 3
    assert admin["reviewed_suggestions"] == 6
    assert admin["suggestion_acceptance_rate"] == pytest.approx(0.5)


def test_inbox_analytics_returns_empty_metrics_for_staff_with_no_assigned_tickets(api):
    for target in ("open", "resolved"):
        ticket = api["session"].get(Ticket, UUID(api[target]))
        ticket.assigned_agent_id = None
    api["session"].commit()
    response = api["client"].get(
        "/tickets/staff/inbox/analytics", headers=headers("staff")
    )
    assert response.status_code == 200
    metrics = response.json()
    assert metrics["total_tickets"] == 0
    assert all(item["count"] == 0 for item in metrics["status_mix"])
    assert metrics["average_first_approval_seconds"] is None
    assert metrics["tickets_with_approval"] == 0
    assert metrics["suggestion_acceptance_rate"] is None


def test_inbox_detail_projects_current_fields_and_safe_timeline(api, monkeypatch):
    ticket = api["session"].get(Ticket, UUID(api["open"]))
    ticket.message = "Updated customer message"
    ticket.category = TicketCategory.SECURITY
    ticket.priority = TicketPriority.URGENT
    ticket.mandatory_escalation = True
    ticket.escalation_reason = "Internal escalation note"
    at = datetime.now(timezone.utc)
    api["session"].add_all(
        [
            TicketAuditEvent(
                ticket_id=ticket.id,
                event_key="status:1",
                event_type="ticket_transition",
                recorded_at=at,
                details={
                    "from_state": None,
                    "to_state": "open",
                    "ticket_version": 1,
                    "actor_id": str(api["users"]["alex"].id),
                },
            ),
            TicketAuditEvent(
                ticket_id=ticket.id,
                event_key="decision:accepted",
                event_type="review_decision",
                recorded_at=at + timedelta(seconds=1),
                details={
                    "action": "handoff",
                    "ticket_version": 1,
                    "reviewer_id": str(api["users"]["staff"].id),
                },
            ),
            TicketAuditEvent(
                ticket_id=ticket.id,
                event_key="attempt:1:finished",
                event_type="tool_attempt_finished",
                recorded_at=at + timedelta(seconds=2),
                details={"tool": "retrieval"},
            ),
            TicketAuditEvent(
                ticket_id=UUID(api["other"]),
                event_key="status:1",
                event_type="ticket_transition",
                recorded_at=at,
                details={"from_state": None, "to_state": "open", "ticket_version": 1},
            ),
        ]
    )
    api["session"].commit()

    # A historical decision must not be used as the current version's review status.
    monkeypatch.setattr(
        tickets, "current_review_status", lambda ticket, user: "not_started"
    )
    response = api["client"].get(
        f"/tickets/staff/inbox/{ticket.id}", headers=headers("staff")
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["message"] == "Updated customer message"
    assert body["category"] == "security"
    assert body["priority"] == "urgent"
    assert body["mandatory_escalation"] is True
    assert body["status"] == "open"
    assert body["version"] == 2
    assert body["review_status"] == "not_started"
    assert "escalation_reason" not in body
    assert "customer_id" not in body
    assert body["older_events_available"] is False
    assert [event["type"] for event in body["timeline"]] == [
        "review_decision",
        "ticket_transition",
    ]
    assert set(body["timeline"][0]) == {
        "type",
        "recorded_at",
        "ticket_version",
        "action",
    }
    assert body["timeline"][0]["action"] == "handoff"
    assert body["timeline"][1]["to_status"] == "open"
    assert "actor_id" not in body["timeline"][1]


def test_detail_and_cross_customer_access(api):
    client = api["client"]

    response = client.get(f"/tickets/{api['open']}", headers=headers())
    assert response.status_code == 200

    response = client.get(f"/tickets/{api['other']}", headers=headers())
    assert response.status_code == 404

    response = client.patch(
        f"/tickets/{api['other']}",
        headers=headers(),
        json={"version": 1, "message": "Unauthorized change"},
    )
    assert response.status_code == 404


def test_update_and_stale_version(api):
    path = f"/tickets/{api['open']}"
    payload = {"version": 1, "message": "How do I invite two teammates?"}

    response = api["client"].patch(path, headers=headers(), json=payload)
    assert response.status_code == 200
    assert response.json()["version"] == 2
    assert response.json()["message"] == payload["message"]

    response = api["client"].patch(path, headers=headers(), json=payload)
    assert response.status_code == 409

    current = api["client"].get(path, headers=headers()).json()
    assert current["version"] == 2
    assert current["message"] == payload["message"]


def test_customer_cannot_change_priority_or_close(api):
    path = f"/tickets/{api['open']}"

    response = api["client"].patch(
        path,
        headers=headers(),
        json={"version": 1, "priority": "high"},
    )
    assert response.status_code == 403

    response = api["client"].post(
        f"/tickets/{api['resolved']}/close",
        headers=headers(),
        json={"version": 1},
    )
    assert response.status_code == 403


def test_staff_cannot_close_open_ticket(api):
    response = api["client"].post(
        f"/tickets/{api['open']}/close",
        headers=headers("staff"),
        json={"version": 1},
    )
    assert response.status_code == 409


@pytest.mark.parametrize("role", ["staff", "admin"])
def test_staff_can_close_resolved_ticket(api, role):
    path = f"/tickets/{api['resolved']}"

    response = api["client"].post(
        f"{path}/close",
        headers=headers(role),
        json={"version": 1},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "closed"
    assert body["closed_at"] is not None
    assert body["resolved_at"] is not None
    assert body["version"] == 2

    api["session"].expire_all()
    saved = api["client"].get(path, headers=headers(role)).json()
    assert saved["status"] == "closed"

    response = api["client"].post(
        f"{path}/close",
        headers=headers(role),
        json={"version": 2},
    )
    assert response.status_code == 409


@pytest.mark.parametrize(
    "payload",
    [
        {"version": 1},
        {"version": 0, "message": "Updated message"},
        {"version": "1", "message": "Updated message"},
        {"version": 1, "message": "   "},
        {"version": 1, "message": None},
        {"version": 1, "status": "resolved"},
    ],
)
def test_invalid_update_requests(api, payload):
    response = api["client"].patch(
        f"/tickets/{api['open']}",
        headers=headers(),
        json=payload,
    )
    assert response.status_code == 422


@pytest.mark.parametrize("payload", [{}, {"version": 0}, {"version": "1"}])
def test_invalid_close_requests(api, payload):
    response = api["client"].post(
        f"/tickets/{api['resolved']}/close",
        headers=headers("staff"),
        json=payload,
    )
    assert response.status_code == 422


def test_staff_can_update_priority(api):
    path = f"/tickets/{api['open']}"
    response = api["client"].patch(
        path,
        headers=headers("staff"),
        json={"version": 1, "priority": "high"},
    )
    assert response.status_code == 200
    assert response.json()["version"] == 2

    api["session"].expire_all()
    ticket = api["session"].scalar(
        select(Ticket).where(
            Ticket.customer_id == api["customers"]["alex"].id,
            Ticket.status == TicketStatus.OPEN,
        )
    )
    assert ticket.priority.value == "high"


def test_staff_cannot_rewrite_customer_message(api):
    response = api["client"].patch(
        f"/tickets/{api['open']}",
        headers=headers("staff"),
        json={"version": 1, "message": "Changed by staff"},
    )
    assert response.status_code == 403


def test_customer_cannot_edit_resolved_ticket(api):
    response = api["client"].patch(
        f"/tickets/{api['resolved']}",
        headers=headers(),
        json={"version": 1, "message": "Changed after resolution"},
    )
    assert response.status_code == 409


def test_close_rejects_stale_version(api):
    response = api["client"].post(
        f"/tickets/{api['resolved']}/close",
        headers=headers("staff"),
        json={"version": 2},
    )
    assert response.status_code == 409


def test_ticket_creation_audits_open_status(api):
    result = api["client"].post(
        "/tickets", headers=headers(), json={"message": "Private ticket content"}
    )
    assert result.status_code == 201
    ticket_id = UUID(result.json()["id"])
    event = (
        api["session"]
        .scalars(
            select(TicketAuditEvent).where(TicketAuditEvent.ticket_id == ticket_id)
        )
        .one()
    )

    assert event.event_type == "ticket_transition"
    assert event.details == {
        "actor_id": str(api["users"]["alex"].id),
        "from_state": None,
        "to_state": "open",
        "ticket_version": 1,
    }


def test_rejected_and_repeated_close_do_not_create_audit_events(api):
    path = f"/tickets/{api['resolved']}/close"
    payload = {"version": 1}
    client = api["client"]

    assert client.post(path, headers=headers(), json=payload).status_code == 403
    assert client.post(path, headers=headers("staff"), json=payload).status_code == 200
    assert client.post(path, headers=headers("staff"), json=payload).status_code == 409

    event = (
        api["session"]
        .scalars(
            select(TicketAuditEvent).where(
                TicketAuditEvent.ticket_id == UUID(api["resolved"])
            )
        )
        .one()
    )
    assert event.details == {
        "actor_id": str(api["users"]["staff"].id),
        "from_state": "resolved",
        "to_state": "closed",
        "ticket_version": 2,
    }


def test_recovery_persists_audit_trail_for_the_ticket(api, monkeypatch):
    session = api["session"]
    monkeypatch.setattr(
        audit,
        "SessionLocal",
        sessionmaker(bind=session.get_bind(), join_transaction_mode="create_savepoint"),
    )
    ticket_id = UUID(api["open"])
    requester = api["users"]["alex"]
    message = "How do I invite a teammate?"
    retriever = Mock()
    retriever.retrieve.return_value = RetrievalEmpty(
        query=message,
        profile_id="a" * 64,
        reason="no_active_documents",
    )
    router = ResilientPolicyToolRouter(
        retriever=retriever,
        subscription=Mock(),
        history=Mock(),
    )

    result = router.execute(
        ClassificationRequest(message=message),
        ClassificationResult(
            category="product_guidance",
            priority="normal",
            route_suggestion="knowledge",
            escalation_flags=(),
            rationale="Synthetic example.",
        ),
        ToolRoutingContext(
            authenticated_user_id=requester.id,
            ticket_id=ticket_id,
            expected_customer_id=api["customers"]["alex"].id,
            policy=ClassificationContext(
                existing_mandatory_escalation=False, required_flags=()
            ),
        ),
    )

    events = session.scalars(
        select(TicketAuditEvent).where(TicketAuditEvent.run_id == result.audit_run_id)
    ).all()
    assert result.audit_run_id is not None
    assert len(events) == 4
    assert {event.ticket_id for event in events} == {ticket_id}
    details = {event.event_key: event.details for event in events}
    assert details["started"]["actor_id"] == str(requester.id)
    assert details["attempt:1:started"]["tool"] == "retrieval"
    assert details["attempt:1:finished"]["outcome"] == "empty"
    assert details["finished"]["to_state"] == "tools_completed"
    assert message not in repr(details)


def test_reviewer_lists_only_assigned_tickets_and_admin_sees_queue(api):
    client = api["client"]
    reviewer = client.get("/tickets", headers=headers("staff"))
    admin = client.get("/tickets", headers=headers("admin"))
    assert reviewer.status_code == admin.status_code == 200
    assert {row["id"] for row in reviewer.json()} == {api["open"], api["resolved"]}
    assert {row["id"] for row in admin.json()} == {
        api["open"],
        api["resolved"],
        api["other"],
    }
    path = f"/tickets/{api['other']}"
    assert client.get(path, headers=headers("staff")).status_code == 404
    assert (
        client.patch(
            path,
            headers=headers("staff"),
            json={"version": 1, "priority": "high"},
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"{path}/close",
            headers=headers("staff"),
            json={"version": 1},
        ).status_code
        == 404
    )
    assert client.get(path, headers=headers("admin")).status_code == 200


def test_only_admin_can_grant_and_remove_review_access(api):
    client = api["client"]
    path = f"/tickets/{api['other']}"
    staff_id = str(api["users"]["staff"].id)
    payload = {"version": 1, "assigned_agent_id": staff_id}
    for user in ("staff", "sam"):
        assert (
            client.put(
                f"{path}/assignment", headers=headers(user), json=payload
            ).status_code
            == 403
        )

    assert (
        client.put(
            f"{path}/assignment",
            headers=headers("admin"),
            json={**payload, "assigned_agent_id": str(api["users"]["sam"].id)},
        ).status_code
        == 422
    )
    response = client.put(f"{path}/assignment", headers=headers("admin"), json=payload)
    assert response.status_code == 200
    assert response.json() == {
        "id": api["other"],
        "assigned_agent_id": staff_id,
        "version": 2,
    }
    assert client.get(path, headers=headers("staff")).status_code == 200
    assert client.get(path, headers=headers("sam")).status_code == 200

    assert (
        client.put(
            f"{path}/assignment",
            headers=headers("admin"),
            json={"version": 1, "assigned_agent_id": None},
        ).status_code
        == 409
    )
    assert (
        client.put(
            f"{path}/assignment",
            headers=headers("admin"),
            json={"version": 2, "assigned_agent_id": None},
        ).status_code
        == 200
    )
    assert client.get(path, headers=headers("staff")).status_code == 404


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE ticket_audit_events SET event_type = 'test_change'",
        "DELETE FROM ticket_audit_events",
        "TRUNCATE ticket_audit_events",
    ],
)
def test_database_rejects_mutation_of_ticket_audit_history(api, statement):
    result = api["client"].post(
        "/tickets", headers=headers(), json={"message": "Test audit history"}
    )
    assert result.status_code == 201
    session = api["session"]

    with pytest.raises(DBAPIError) as failure, session.begin_nested():
        session.execute(text(statement))
    assert failure.value.orig.sqlstate == "55000"

    event = session.scalars(
        select(TicketAuditEvent).where(
            TicketAuditEvent.ticket_id == UUID(result.json()["id"])
        )
    ).one()
    assert event.event_type == "ticket_transition"
    assert event.details["to_state"] == "open"
