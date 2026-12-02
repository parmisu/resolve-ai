from datetime import datetime, timezone

from pydantic import ValidationError
from sqlalchemy import and_, or_, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError

from app.config import get_settings
from app.models import Customer, Subscription, Ticket, User
from app.models.enums import UserRole
from app.tools.subscription_schemas import (
    SubscriptionLookupContext,
    SubscriptionLookupFailure,
    SubscriptionLookupResult,
    SubscriptionLookupSuccess,
    SubscriptionSnapshot,
)


class SyntheticSubscriptionTool:
    """Read synthetic subscription facts for an authorized ticket.

    The caller must supply authenticated server-owned context.
    UUID validation does not authenticate a caller.
    """

    def __init__(self, engine: Engine):
        self._engine = engine

    def lookup(
        self,
        context: SubscriptionLookupContext,
    ) -> SubscriptionLookupResult:
        try:
            context = SubscriptionLookupContext.model_validate(context)
        except ValidationError:
            return SubscriptionLookupFailure(code="invalid_request")

        if get_settings().app_env != "development":
            return SubscriptionLookupFailure(code="environment_not_allowed")

        requester = User.__table__.alias("requester")
        owner = User.__table__.alias("owner")
        customer = Customer.__table__
        ticket = Ticket.__table__
        subscription = Subscription.__table__

        permitted = or_(
            and_(
                requester.c.role == UserRole.CUSTOMER,
                requester.c.id == customer.c.user_id,
            ),
            requester.c.role.in_([UserRole.SUPPORT_AGENT, UserRole.ADMINISTRATOR]),
        )

        statement = (
            select(
                subscription.c.id.label("subscription_id"),
                customer.c.id.label("customer_id"),
                subscription.c.plan_code,
                subscription.c.status,
                subscription.c.current_period_start,
                subscription.c.current_period_end,
                subscription.c.cancel_at_period_end,
                subscription.c.updated_at.label("record_updated_at"),
            )
            .select_from(
                ticket.join(customer, ticket.c.customer_id == customer.c.id)
                .join(owner, owner.c.id == customer.c.user_id)
                .join(
                    requester,
                    requester.c.id == context.authenticated_user_id,
                )
                .outerjoin(
                    subscription,
                    subscription.c.customer_id == customer.c.id,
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
                    connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                    connection.exec_driver_sql("SET LOCAL statement_timeout = '5s'")
                    connection.exec_driver_sql("SET LOCAL lock_timeout = '2s'")
                    row = connection.execute(statement).mappings().one_or_none()

                    if row is None:
                        # Missing and inaccessible tickets are indistinguishable.
                        return SubscriptionLookupFailure(code="access_denied")

                    if row["subscription_id"] is None:
                        return SubscriptionLookupFailure(code="subscription_not_found")

                    snapshot = SubscriptionSnapshot.model_validate(
                        {
                            **dict(row),
                            "observed_at": datetime.now(timezone.utc),
                        }
                    )

                    return SubscriptionLookupSuccess(subscription=snapshot)

        except SQLAlchemyTimeoutError:
            return SubscriptionLookupFailure(code="database_timeout")
        except DBAPIError as exc:
            sqlstate = getattr(exc.orig, "sqlstate", None)
            if sqlstate in {"57014", "55P03"}:
                return SubscriptionLookupFailure(code="database_timeout")
            return SubscriptionLookupFailure(code="database_unavailable")
        except SQLAlchemyError:
            return SubscriptionLookupFailure(code="database_unavailable")
        except (ValidationError, ValueError, LookupError):
            return SubscriptionLookupFailure(code="invalid_subscription_data")
