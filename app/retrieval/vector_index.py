"""Atomically index active knowledge chunks using pgvector."""

from dataclasses import dataclass

from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from app.models.embedding import KnowledgeEmbedding
from app.models.knowledge import KnowledgeChunk
from app.retrieval.embeddings import (
    EmbeddingError,
    OllamaEmbedder,
    document_input_sha256,
)

# Must match the lock used by document ingestion.
INGESTION_LOCK_ID = 74120312


@dataclass(frozen=True)
class EmbeddingIndexResult:
    profile_id: str
    model_name: str
    model_digest: str
    active_chunks: int
    created_embeddings: int
    reused_embeddings: int


def index_active_chunks(
    database_engine: Engine,
    embedder: OllamaEmbedder,
    *,
    batch_size: int = 8,
) -> EmbeddingIndexResult:
    """Index one active snapshot; commit only after every batch succeeds."""
    if isinstance(batch_size, bool) or not isinstance(batch_size, int):
        raise ValueError("batch_size must be an integer.")
    if not 1 <= batch_size <= 64:
        raise ValueError("batch_size must be between 1 and 64.")

    profile = embedder.profile
    profile_id = profile.profile_id
    created = 0
    reused = 0

    with Session(database_engine) as session, session.begin():
        session.execute(
            text("SELECT pg_advisory_xact_lock(:lock_id)"),
            {"lock_id": INGESTION_LOCK_ID},
        )

        chunks = list(
            session.scalars(
                select(KnowledgeChunk)
                .where(KnowledgeChunk.is_active.is_(True))
                .order_by(KnowledgeChunk.chunk_id)
            )
        )
        if not chunks:
            raise EmbeddingError(
                "No active knowledge chunks found. Run ingestion first."
            )

        embedder.verify_model()
        pending = []

        for chunk in chunks:
            input_hash = document_input_sha256(chunk.chunk_text)
            existing = session.get(
                KnowledgeEmbedding,
                (chunk.chunk_id, profile_id),
            )

            if existing is None:
                pending.append((chunk, input_hash))
                continue

            if (
                existing.model_name != profile.model_name
                or existing.model_digest != profile.model_digest
                or existing.input_sha256 != input_hash
            ):
                raise EmbeddingError(
                    "Stored embedding metadata conflicts with its profile "
                    f"or chunk: {chunk.chunk_id}"
                )
            reused += 1

        for start in range(0, len(pending), batch_size):
            batch = pending[start : start + batch_size]
            vectors = embedder.embed_documents([chunk.chunk_text for chunk, _ in batch])

            if len(vectors) != len(batch):
                raise EmbeddingError(
                    "Embedding count does not match the indexing batch."
                )

            for (chunk, input_hash), vector in zip(batch, vectors, strict=True):
                session.add(
                    KnowledgeEmbedding(
                        chunk_id=chunk.chunk_id,
                        profile_id=profile_id,
                        model_name=profile.model_name,
                        model_digest=profile.model_digest,
                        input_sha256=input_hash,
                        embedding=vector,
                    )
                )
                created += 1

            session.flush()

        # Verify even when every embedding was reused.
        embedder.verify_model()

        result = EmbeddingIndexResult(
            profile_id=profile_id,
            model_name=profile.model_name,
            model_digest=profile.model_digest,
            active_chunks=len(chunks),
            created_embeddings=created,
            reused_embeddings=reused,
        )

    return result
