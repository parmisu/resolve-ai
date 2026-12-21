"""Authorization predicates shared by ticket APIs and customer tools."""

from sqlalchemy import and_, or_

from app.models.enums import UserRole

REVIEW_ROLES = (UserRole.SUPPORT_AGENT, UserRole.ADMINISTRATOR)


def ticket_scope(*, actor_id, role, customer_user_id, assigned_agent_id):
    """Filter ticket rows using the authenticated actor or joined user columns."""
    return or_(
        role == UserRole.ADMINISTRATOR,
        and_(role == UserRole.SUPPORT_AGENT, assigned_agent_id == actor_id),
        and_(role == UserRole.CUSTOMER, customer_user_id == actor_id),
    )
