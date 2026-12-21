from datetime import datetime, timezone

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError

from app.config import get_settings
from app.models import Customer, Ticket, User
from app.models.enums import UserRole
from app.ticket_access import ticket_scope
from app.tools.ticket_history_schemas import (
    TicketHistoryContext,
    TicketHistoryFailure,
    TicketHistoryItem,
    TicketHistoryQuery,
    TicketHistoryResult,
    TicketHistorySuccess,
)


class SyntheticTicketHistoryTool:
    """Read bounded ticket history for the current ticket's customer.

    Authentication is the caller's responsibility. Context must be bound
    by the application, never supplied by the model or customer message.
    Returned message excerpts remain untrusted customer content.
    """

    def __init__(self, engine: Engine):
        self._engine = engine

    def lookup(
        self,
        context: TicketHistoryContext,
        query: TicketHistoryQuery,
    ) -> TicketHistoryResult:
        try:
            context = TicketHistoryContext.model_validate(context)
            query = TicketHistoryQuery.model_validate(query)
        except ValidationError:
            return TicketHistoryFailure(code="invalid_request")

        if get_settings().app_env != "development":
            return TicketHistoryFailure(code="environment_not_allowed")

        requester = User.__table__.alias("requester")
        owner = User.__table__.alias("owner")
        customer = Customer.__table__
        ticket = Ticket.__table__

        permitted = ticket_scope(
            actor_id=requester.c.id,
            role=requester.c.role,
            customer_user_id=customer.c.user_id,
            assigned_agent_id=ticket.c.assigned_agent_id,
        )

        scope_statement = (
            select(customer.c.id, requester.c.role)
            .select_from(
                ticket.join(customer, ticket.c.customer_id == customer.c.id)
                .join(owner, owner.c.id == customer.c.user_id)
                .join(
                    requester,
                    requester.c.id == context.authenticated_user_id,
                )
            )
            .where(
                ticket.c.id == context.ticket_id,
                requester.c.is_active.is_(True),
                requester.c.auth_subject.startswith("synthetic:"),
                owner.c.is_active.is_(True),
                owner.c.role == UserRole.CUSTOMER,
                owner.c.auth_subject.startswith("synthetic:"),
                permitted,
            )
        )

        try:
            with self._engine.connect() as connection:
                with connection.begin():
                    # Authorization and history use the same database snapshot.
                    connection.exec_driver_sql(
                        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
                    )
                    connection.exec_driver_sql("SET LOCAL statement_timeout = '5s'")
                    connection.exec_driver_sql("SET LOCAL lock_timeout = '2s'")

                    scope = connection.execute(scope_statement).one_or_none()

                    if scope is None:
                        # Do not reveal whether another customer's ticket exists.
                        return TicketHistoryFailure(code="access_denied")

                    customer_id, role = scope
                    history_statement = (
                        select(
                            ticket.c.id.label("ticket_id"),
                            ticket.c.status,
                            func.substr(ticket.c.message, 1, 1000).label(
                                "message_excerpt"
                            ),
                            (func.char_length(ticket.c.message) > 1000).label(
                                "message_truncated"
                            ),
                            ticket.c.created_at,
                            ticket.c.updated_at,
                            ticket.c.version,
                        )
                        .where(
                            ticket.c.customer_id == customer_id,
                            ticket.c.id != context.ticket_id,
                        )
                        .order_by(
                            ticket.c.created_at.desc(),
                            ticket.c.id.desc(),
                        )
                        .limit(query.limit + 1)
                    )

                    if role == UserRole.SUPPORT_AGENT:
                        history_statement = history_statement.where(
                            ticket.c.assigned_agent_id == context.authenticated_user_id
                        )

                    rows = connection.execute(history_statement).mappings().all()

                    items = tuple(
                        TicketHistoryItem.model_validate(dict(row))
                        for row in rows[: query.limit]
                    )

                    return TicketHistorySuccess(
                        customer_id=customer_id,
                        items=items,
                        has_more=len(rows) > query.limit,
                        observed_at=datetime.now(timezone.utc),
                    )

        except SQLAlchemyTimeoutError:
            return TicketHistoryFailure(code="database_timeout")
        except DBAPIError as exc:
            sqlstate = getattr(exc.orig, "sqlstate", None)
            if sqlstate in {"57014", "55P03"}:
                return TicketHistoryFailure(code="database_timeout")
            return TicketHistoryFailure(code="database_unavailable")
        except SQLAlchemyError:
            return TicketHistoryFailure(code="database_unavailable")
        except (ValidationError, ValueError, LookupError):
            return TicketHistoryFailure(code="invalid_history_data")
