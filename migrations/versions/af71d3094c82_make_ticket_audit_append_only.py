"""Protect the ticket audit trail from in-place mutation.

Revision ID: af71d3094c82
Revises: 7bdb36ef412a
"""

from alembic import op

revision = "af71d3094c82"
down_revision = "7bdb36ef412a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION prevent_ticket_audit_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Ticket audit events are append-only'
                USING ERRCODE = '55000';
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER ticket_audit_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON ticket_audit_events
        FOR EACH STATEMENT EXECUTE FUNCTION prevent_ticket_audit_mutation()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER ticket_audit_append_only ON ticket_audit_events")
    op.execute("DROP FUNCTION prevent_ticket_audit_mutation()")
