from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Customer, Subscription, Ticket, User
from app.models.enums import SubscriptionStatus, UserRole
from app.tools import subscription as module
from app.tools.subscription import SyntheticSubscriptionTool
from app.tools.subscription_schemas import SubscriptionLookupContext


@pytest.fixture
def data(monkeypatch):
    monkeypatch.setattr(
        module,
        "get_settings",
        lambda: SimpleNamespace(app_env="development"),
    )

    test_url = get_settings().database_url.set(database="resolve_ai_test")
    admin_engine = create_engine(test_url)
    schema = f"subscription_tool_{uuid4().hex}"
    test_engine = None

    try:
        with admin_engine.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))

        test_engine = create_engine(
            test_url,
            connect_args={"options": f"-csearch_path={schema}"},
        )

        for model in (User, Customer, Subscription, Ticket):
            model.__table__.create(test_engine)

        with Session(test_engine) as session:
            alex = User(
                auth_subject="synthetic:alex",
                role=UserRole.CUSTOMER,
            )
            sam = User(
                auth_subject="synthetic:sam",
                role=UserRole.CUSTOMER,
            )
            staff = User(
                auth_subject="synthetic:staff",
                role=UserRole.SUPPORT_AGENT,
            )
            administrator = User(
                auth_subject="synthetic:admin",
                role=UserRole.ADMINISTRATOR,
            )
            session.add_all([alex, sam, staff, administrator])
            session.flush()

            customer = Customer(
                user_id=alex.id,
                display_name="Synthetic Alex",
                email="alex@example.com",
            )
            session.add(customer)
            session.flush()

            ticket = Ticket(
                assigned_agent_id=staff.id,
                customer_id=customer.id,
                message="Which subscription do I have?",
            )
            subscription = Subscription(
                customer_id=customer.id,
                plan_code="team",
                status=SubscriptionStatus.ACTIVE,
                current_period_start=datetime(2026, 11, 1, tzinfo=timezone.utc),
                current_period_end=datetime(2026, 12, 1, tzinfo=timezone.utc),
                cancel_at_period_end=True,
            )
            session.add_all([ticket, subscription])
            session.flush()

            ids = {
                "alex": alex.id,
                "sam": sam.id,
                "staff": staff.id,
                "admin": administrator.id,
                "customer": customer.id,
                "ticket": ticket.id,
                "subscription": subscription.id,
            }
            session.commit()

        yield {
            **ids,
            "engine": test_engine,
            "tool": SyntheticSubscriptionTool(test_engine),
        }
    finally:
        if test_engine is not None:
            test_engine.dispose()
        with admin_engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin_engine.dispose()


def lookup(data, user="alex", ticket_id=None):
    return data["tool"].lookup(
        SubscriptionLookupContext(
            authenticated_user_id=data[user],
            ticket_id=ticket_id or data["ticket"],
        )
    )


def test_owner_receives_stored_facts_without_changes(data):
    with data["engine"].connect() as connection:
        before = dict(
            connection.execute(Subscription.__table__.select()).mappings().one()
        )

    result = lookup(data)

    assert result.status == "ok"
    assert result.subscription.customer_id == data["customer"]
    assert result.subscription.plan_code == "team"
    assert result.subscription.status == SubscriptionStatus.ACTIVE
    assert result.subscription.cancel_at_period_end is True
    assert result.subscription.current_period_end.year == 2026
    assert result.subscription.source == "synthetic_subscription_database"

    serialized = result.model_dump_json()
    assert "alex@example.com" not in serialized
    assert "synthetic:alex" not in serialized

    with data["engine"].connect() as connection:
        after = dict(
            connection.execute(Subscription.__table__.select()).mappings().one()
        )
    assert after == before


@pytest.mark.parametrize("user", ["staff", "admin"])
def test_active_staff_can_read_ticket_owner_subscription(data, user):
    result = lookup(data, user)
    assert result.status == "ok"
    assert result.subscription.customer_id == data["customer"]


def test_other_customer_and_missing_ticket_have_same_error(data):
    other_customer = lookup(data, "sam")
    missing_ticket = lookup(data, ticket_id=uuid4())

    assert other_customer.model_dump() == missing_ticket.model_dump()
    assert other_customer.code == "access_denied"
    assert "subscription" not in other_customer.model_dump()


@pytest.mark.parametrize("user", ["alex", "staff"])
def test_inactive_requester_is_denied(data, user):
    with Session(data["engine"]) as session:
        session.get(User, data[user]).is_active = False
        session.commit()

    assert lookup(data, user).code == "access_denied"


def test_staff_cannot_read_inactive_customer_subscription(data):
    with Session(data["engine"]) as session:
        session.get(User, data["alex"]).is_active = False
        session.commit()

    assert lookup(data, "staff").code == "access_denied"


@pytest.mark.parametrize("user", ["alex", "staff"])
def test_non_synthetic_identity_is_denied(data, user):
    with Session(data["engine"]) as session:
        session.get(User, data[user]).auth_subject = f"external:{user}"
        session.commit()

    assert lookup(data, "staff").code == "access_denied"


def test_missing_subscription_is_not_a_guessed_plan(data):
    with Session(data["engine"]) as session:
        session.delete(session.get(Subscription, data["subscription"]))
        session.commit()

    result = lookup(data)
    assert result.code == "subscription_not_found"
    assert "subscription" not in result.model_dump()


@pytest.mark.parametrize("status", list(SubscriptionStatus))
def test_subscription_status_is_preserved(data, status):
    with Session(data["engine"]) as session:
        session.get(Subscription, data["subscription"]).status = status
        session.commit()

    result = lookup(data)
    assert result.status == "ok"
    assert result.subscription.status == status


def test_invalid_context_does_not_connect():
    engine = Mock()
    result = SyntheticSubscriptionTool(engine).lookup(
        {"authenticated_user_id": "invalid", "ticket_id": str(uuid4())}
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
    result = SyntheticSubscriptionTool(engine).lookup(
        SubscriptionLookupContext(
            authenticated_user_id=uuid4(),
            ticket_id=uuid4(),
        )
    )
    assert result.code == "environment_not_allowed"
    engine.connect.assert_not_called()


@pytest.mark.parametrize(
    ("exception", "code"),
    [
        (
            OperationalError("SELECT secret", {}, Exception("private details")),
            "database_unavailable",
        ),
        (
            SQLAlchemyTimeoutError("private pool details"),
            "database_timeout",
        ),
    ],
)
def test_database_failures_are_typed_and_sanitized(monkeypatch, exception, code):
    monkeypatch.setattr(
        module,
        "get_settings",
        lambda: SimpleNamespace(app_env="development"),
    )
    engine = Mock()
    engine.connect.side_effect = exception

    result = SyntheticSubscriptionTool(engine).lookup(
        SubscriptionLookupContext(
            authenticated_user_id=uuid4(),
            ticket_id=uuid4(),
        )
    )

    assert result.code == code
    assert "private" not in result.model_dump_json()
    assert "SELECT" not in result.model_dump_json()


def test_reviewer_loses_subscription_scope_when_assignment_is_removed(data):
    with Session(data["engine"]) as session:
        session.get(Ticket, data["ticket"]).assigned_agent_id = None
        session.commit()

    assert lookup(data, "staff").code == "access_denied"
    assert lookup(data, "alex").status == "ok"
    assert lookup(data, "admin").status == "ok"
