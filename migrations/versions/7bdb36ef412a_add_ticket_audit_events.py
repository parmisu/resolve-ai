"""Add ticket audit events.

Revision ID: 7bdb36ef412a
Revises: 241f9d715b68
"""

import sqlalchemy as sa
from alembic import op

revision = "7bdb36ef412a"
down_revision = "241f9d715b68"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ticket_audit_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "ticket_id",
            sa.Uuid(),
            sa.ForeignKey("tickets.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("run_id", sa.Uuid()),
        sa.Column("event_key", sa.String(50), nullable=False),
        sa.Column("event_type", sa.String(40), nullable=False),
        sa.Column("details", sa.JSON(), nullable=False),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("run_id", "event_key", name="uq_ticket_audit_run_event"),
    )
    op.create_index(
        "ix_ticket_audit_events_ticket_time",
        "ticket_audit_events",
        ["ticket_id", "recorded_at", "id"],
    )


def downgrade() -> None:
    op.drop_table("ticket_audit_events")
