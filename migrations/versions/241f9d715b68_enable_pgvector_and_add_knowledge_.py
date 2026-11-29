"""Enable pgvector and add knowledge embeddings.

Revision ID: 241f9d715b68
Revises: db7517146752
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector

revision: str = "241f9d715b68"
down_revision: Union[str, Sequence[str], None] = "db7517146752"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.create_table(
        "knowledge_embeddings",
        sa.Column("chunk_id", sa.String(64), nullable=False),
        sa.Column("profile_id", sa.String(64), nullable=False),
        sa.Column("model_name", sa.String(200), nullable=False),
        sa.Column("model_digest", sa.String(100), nullable=False),
        sa.Column("input_sha256", sa.String(64), nullable=False),
        sa.Column("embedding", Vector(768), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["chunk_id"],
            ["knowledge_chunks.chunk_id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("chunk_id", "profile_id"),
    )


def downgrade() -> None:
    op.drop_table("knowledge_embeddings")
    # Keep the extension because other objects may depend on it.
