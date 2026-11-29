from datetime import datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import DateTime, ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class KnowledgeEmbedding(Base):
    __tablename__ = "knowledge_embeddings"

    chunk_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("knowledge_chunks.chunk_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    profile_id: Mapped[str] = mapped_column(
        String(64),
        primary_key=True,
    )
    model_name: Mapped[str] = mapped_column(String(200), nullable=False)
    model_digest: Mapped[str] = mapped_column(String(100), nullable=False)
    input_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    embedding: Mapped[list[float]] = mapped_column(
        Vector(768),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
