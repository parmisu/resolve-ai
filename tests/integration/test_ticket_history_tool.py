from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Customer, Ticket, User
from app.models.enums import UserRole
from app.tools import ticket_history as module
from app.tools.ticket_history import SyntheticTicketHistoryTool
from app.tools.ticket_history_schemas import (
    TicketHistoryContext,
    TicketHistoryQuery,
)


@pytest.fixture
def data(monkeypatch):
    monkeypatch.setattr(
        module,
        "get_settings",
        lambda: SimpleNamespace(app_env="development"),
    )
    test_url = get_settings().database_url.set(database="resolve_ai_test")
    admin_engine = create_engine(test_url)
    schema = f"ticket_history_{uuid4().hex}"
    test_engine = None

    try:
        with admin_engine.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))

        test_engine = create_engine(
            test_url,
            connect_args={"options": f"-csearch_path={schema}"},
        )
        for model in (User, Customer, Ticket):
            model.__table__.create(test_engine)

        with Session(test_engine) as session:
            users = {}
            for name, role in [
                ("alex", UserRole.CUSTOMER),
                ("sam", UserRole.CUSTOMER),
                ("staff", UserRole.SUPPORT_AGENT),
                ("admin", UserRole.ADMINISTRATOR),
            ]:
                user = User(auth_subject=f"synthetic:{name}", role=role)
                session.add(user)
                users[name] = user

            session.flush()

            customers = {}
            for name in ("alex", "sam"):
                customer = Customer(
                    user_id=users[name].id,
                    display_name=name,
                    email=f"{name}@example.com",
                )
                session.add(customer)
                customers[name] = customer

            session.flush()

            timestamp = datetime(2026, 11, 28, tzinfo=timezone.utc)
            current = Ticket(
                assigned_agent_id=users["staff"].id,
                id=UUID(int=100),
                customer_id=customers["alex"].id,
                message="Current question",
                created_at=timestamp + timedelta(days=1),
            )
            old = Ticket(
                id=UUID(int=1),
                customer_id=customers["alex"].id,
                message="Older question",
                created_at=timestamp - timedelta(days=1),
            )
            tied = Ticket(
                assigned_agent_id=users["staff"].id,
                id=UUID(int=2),
                customer_id=customers["alex"].id,
                message="Another question",
                created_at=timestamp,
            )
            long = Ticket(
                assigned_agent_id=users["staff"].id,
                id=UUID(int=3),
                customer_id=customers["alex"].id,
                message="A" * 1001,
                created_at=timestamp,
            )
            other = Ticket(
                assigned_agent_id=users["staff"].id,
                id=UUID(int=200),
                customer_id=customers["sam"].id,
                message="Private Sam message",
                created_at=timestamp + timedelta(days=2),
            )

            session.add_all([current, old, tied, long, other])
            session.flush()

            ids = {
                **{name: user.id for name, user in users.items()},
                "customer": customers["alex"].id,
                "current": current.id,
                "other": other.id,
                "expected": (long.id, tied.id, old.id),
            }
            session.commit()

        yield {
            **ids,
            "engine": test_engine,
            "tool": SyntheticTicketHistoryTool(test_engine),
        }
    finally:
        if test_engine is not None:
            test_engine.dispose()
        with admin_engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin_engine.dispose()


def lookup(data, user="alex", ticket_id=None, limit=5):
    return data["tool"].lookup(
        TicketHistoryContext(
            authenticated_user_id=data[user],
            ticket_id=ticket_id or data["current"],
        ),
        TicketHistoryQuery(limit=limit),
    )


def test_history_is_scoped_ordered_and_excludes_current_ticket(data):
    result = lookup(data)

    assert result.status == "ok"
    assert result.customer_id == data["customer"]
    assert tuple(item.ticket_id for item in result.items) == data["expected"]
    assert result.has_more is False
    assert result.source == "synthetic_ticket_database"
    assert "Private Sam message" not in result.model_dump_json()
    assert "alex@example.com" not in result.model_dump_json()
    assert "escalation_reason" not in result.model_dump_json()


def test_limit_and_has_more(data):
    result = lookup(data, limit=2)
    assert tuple(item.ticket_id for item in result.items) == data["expected"][:2]
    assert result.has_more is True

    exact = lookup(data, limit=3)
    assert len(exact.items) == 3
    assert exact.has_more is False


def test_message_excerpt_is_bounded_without_modifying_storage(data):
    result = lookup(data)
    item = result.items[0]

    assert item.message_excerpt == "A" * 1000
    assert item.message_truncated is True
    assert result.items[1].message_truncated is False

    with Session(data["engine"]) as session:
        saved = session.get(Ticket, item.ticket_id)
        assert saved.message == "A" * 1001
        assert saved.version == 1


def test_authorized_customer_with_no_other_tickets_gets_empty_success(data):
    result = lookup(data, user="sam", ticket_id=data["other"])
    assert result.status == "ok"
    assert result.items == ()
    assert result.has_more is False


@pytest.mark.parametrize("user", ["staff", "admin"])
def test_staff_history_remains_scoped_to_ticket_customer(data, user):
    result = lookup(data, user=user)
    assert result.status == "ok"
    expected = data["expected"][:2] if user == "staff" else data["expected"]
    assert tuple(item.ticket_id for item in result.items) == expected
    assert "Private Sam message" not in result.model_dump_json()


def test_cross_customer_and_missing_ticket_are_indistinguishable(data):
    foreign = lookup(data, ticket_id=data["other"])
    missing = lookup(data, ticket_id=uuid4())

    assert foreign.code == "access_denied"
    assert foreign.model_dump() == missing.model_dump()


@pytest.mark.parametrize("user", ["alex", "staff"])
def test_inactive_requester_is_denied(data, user):
    with Session(data["engine"]) as session:
        session.get(User, data[user]).is_active = False
        session.commit()

    assert lookup(data, user=user).code == "access_denied"


def test_inactive_owner_is_denied_for_staff(data):
    with Session(data["engine"]) as session:
        session.get(User, data["alex"]).is_active = False
        session.commit()

    assert lookup(data, user="staff").code == "access_denied"


@pytest.mark.parametrize("user", ["alex", "staff"])
def test_non_synthetic_owner_or_requester_is_denied(data, user):
    with Session(data["engine"]) as session:
        session.get(User, data[user]).auth_subject = f"external:{user}"
        session.commit()

    assert lookup(data, user="staff").code == "access_denied"


@pytest.mark.parametrize(
    "query",
    [
        {"limit": 0},
        {"limit": 21},
        {"limit": True},
        {"limit": "5"},
        {"limit": 1.5},
        {"customer_id": str(uuid4())},
        {"offset": 1},
    ],
)
def test_invalid_query_does_not_connect(query):
    engine = Mock()
    result = SyntheticTicketHistoryTool(engine).lookup(
        TicketHistoryContext(
            authenticated_user_id=uuid4(),
            ticket_id=uuid4(),
        ),
        query,
    )
    assert result.code == "invalid_request"
    engine.connect.assert_not_called()


def test_invalid_context_does_not_connect():
    engine = Mock()
    result = SyntheticTicketHistoryTool(engine).lookup(
        {"authenticated_user_id": "invalid", "ticket_id": str(uuid4())},
        TicketHistoryQuery(),
    )
    assert result.code == "invalid_request"
    engine.connect.assert_not_called()


def test_environment_gate_does_not_connect(monkeypatch):
    monkeypatch.setattr(
        module,
        "get_settings",
        lambda: SimpleNamespace(app_env="production"),
    )
    engine = Mock()
    result = SyntheticTicketHistoryTool(engine).lookup(
        TicketHistoryContext(
            authenticated_user_id=uuid4(),
            ticket_id=uuid4(),
        ),
        TicketHistoryQuery(),
    )
    assert result.code == "environment_not_allowed"
    engine.connect.assert_not_called()


class FakeDatabaseError(Exception):
    def __init__(self, sqlstate):
        super().__init__("private database details")
        self.sqlstate = sqlstate


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            SQLAlchemyTimeoutError("private pool details"),
            "database_timeout",
        ),
        (
            OperationalError("private SQL", {}, FakeDatabaseError("57014")),
            "database_timeout",
        ),
        (
            OperationalError("private SQL", {}, FakeDatabaseError("55P03")),
            "database_timeout",
        ),
        (
            OperationalError("private SQL", {}, FakeDatabaseError("08006")),
            "database_unavailable",
        ),
    ],
)
def test_database_errors_are_typed_and_sanitized(monkeypatch, error, expected):
    monkeypatch.setattr(
        module,
        "get_settings",
        lambda: SimpleNamespace(app_env="development"),
    )
    engine = Mock()
    engine.connect.side_effect = error

    result = SyntheticTicketHistoryTool(engine).lookup(
        TicketHistoryContext(
            authenticated_user_id=uuid4(),
            ticket_id=uuid4(),
        ),
        TicketHistoryQuery(),
    )

    assert result.code == expected
    assert "private" not in result.model_dump_json()
    assert "items" not in result.model_dump()


def test_reviewer_cannot_anchor_history_to_unassigned_ticket(data):
    result = lookup(data, "staff", ticket_id=data["expected"][-1])
    assert result.code == "access_denied"
    assert lookup(data, "admin", ticket_id=data["expected"][-1]).status == "ok"
