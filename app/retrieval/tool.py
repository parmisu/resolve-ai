"""Typed retrieval over the active knowledge snapshot."""

import math
from typing import Protocol

from sqlalchemy import Engine, and_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.embedding import KnowledgeEmbedding
from app.models.knowledge import KnowledgeChunk, KnowledgeDocument
from app.retrieval.chunking import canonical_json, sha256_text
from app.retrieval.embeddings import (
    EmbeddingError,
    EmbeddingProfile,
    document_input_sha256,
    validate_vector,
)
from app.retrieval.ranking import rank_hits
from app.retrieval.schemas import (
    Citation,
    RetrievalEmpty,
    RetrievalHit,
    RetrievalQuery,
    RetrievalResult,
    RetrievalSuccess,
    RetrievalUnavailable,
)
from app.retrieval.vector_index import INGESTION_LOCK_ID

IDENTITY_FIELDS = (
    "metadata_schema_version",
    "document_id",
    "document_version",
    "document_sha256",
    "normalization_version",
    "chunker_version",
    "chunker_config_json",
    "section_anchor",
    "chunk_index",
    "body_char_start",
    "body_char_end",
    "chunk_sha256",
)


class QueryEmbedder(Protocol):
    @property
    def profile(self) -> EmbeddingProfile: ...

    def embed_query(self, text: str) -> list[float]: ...


def build_citation(
    chunk: KnowledgeChunk,
    document: KnowledgeDocument,
) -> Citation:
    """Validate stored provenance before exposing it as evidence."""
    metadata = chunk.chunk_metadata
    if not isinstance(metadata, dict):
        raise ValueError("Chunk metadata must be an object.")

    citation = Citation.model_validate(
        {name: metadata[name] for name in Citation.model_fields}
    )

    if (
        citation.chunk_id != chunk.chunk_id
        or citation.document_id != document.document_id
        or citation.document_version != document.document_version
        or citation.document_sha256 != document.document_sha256
        or citation.source_path != document.source_path
        or citation.ingestion_run_id != chunk.last_ingestion_run_id
        or citation.ingested_at != chunk.ingested_at
    ):
        raise ValueError("Citation does not match its stored records.")

    if (
        metadata["metadata_schema_version"] != 1
        or metadata["document_status"] != "active"
        or citation.chunk_sha256 != sha256_text(chunk.chunk_text)
        or citation.body_char_end - citation.body_char_start != len(chunk.chunk_text)
    ):
        raise ValueError("Chunk content or metadata is inconsistent.")

    identity = {name: metadata[name] for name in IDENTITY_FIELDS}
    if sha256_text(canonical_json(identity)) != chunk.chunk_id:
        raise ValueError("Deterministic chunk identity does not match.")

    return citation


class RetrievalTool:
    def __init__(
        self,
        database_engine: Engine,
        embedder: QueryEmbedder,
    ) -> None:
        self.database_engine = database_engine
        self.embedder = embedder

    def retrieve(self, request: RetrievalQuery) -> RetrievalResult:
        # Invalid input is a caller validation error, not an empty result.
        request = RetrievalQuery.model_validate(request)
        profile = self.embedder.profile

        try:
            vector = validate_vector(self.embedder.embed_query(request.query))
        except EmbeddingError:
            return RetrievalUnavailable(
                query=request.query,
                reason="embedding_unavailable",
            )

        try:
            with Session(self.database_engine) as session, session.begin():
                # Readers can run together; ingestion/indexing writers wait.
                session.execute(
                    text("SELECT pg_advisory_xact_lock_shared(:lock_id)"),
                    {"lock_id": INGESTION_LOCK_ID},
                )

                distance = KnowledgeEmbedding.embedding.cosine_distance(vector).label(
                    "distance"
                )

                statement = (
                    select(
                        KnowledgeChunk,
                        KnowledgeDocument,
                        KnowledgeEmbedding,
                        distance,
                    )
                    .select_from(KnowledgeChunk)
                    .join(
                        KnowledgeDocument,
                        KnowledgeDocument.id == KnowledgeChunk.document_revision_id,
                    )
                    .outerjoin(
                        KnowledgeEmbedding,
                        and_(
                            KnowledgeEmbedding.chunk_id == KnowledgeChunk.chunk_id,
                            KnowledgeEmbedding.profile_id == profile.profile_id,
                        ),
                    )
                    .where(KnowledgeChunk.is_active.is_(True))
                    .order_by(
                        distance.asc().nulls_last(),
                        KnowledgeChunk.chunk_id,
                    )
                )
                rows = session.execute(statement).all()

                if not rows:
                    return RetrievalEmpty(
                        query=request.query,
                        profile_id=profile.profile_id,
                        reason="no_active_documents",
                    )

                if any(row[2] is None for row in rows):
                    return RetrievalUnavailable(
                        query=request.query,
                        reason="index_not_ready",
                    )

                hits = []
                for chunk, document, embedding, distance_value in rows:
                    if (
                        embedding.model_name != profile.model_name
                        or embedding.model_digest != profile.model_digest
                        or embedding.input_sha256
                        != document_input_sha256(chunk.chunk_text)
                    ):
                        raise ValueError("Embedding provenance mismatch.")

                    citation = build_citation(chunk, document)

                    if distance_value is None:
                        raise ValueError("Missing vector distance.")

                    score = 1.0 - float(distance_value)
                    if not math.isfinite(score):
                        raise ValueError("Nonfinite similarity.")
                    if not -1.000001 <= score <= 1.000001:
                        raise ValueError("Invalid similarity range.")

                    # Account for tiny floating-point rounding differences.
                    score = max(-1.0, min(1.0, score))

                    if score >= request.min_similarity:
                        hits.append(
                            RetrievalHit(
                                text=chunk.chunk_text,
                                similarity=score,
                                citation=citation,
                            )
                        )

                had_candidates = bool(hits)
                hits = rank_hits(request.query, hits)

                if not hits:
                    return RetrievalEmpty(
                        query=request.query,
                        profile_id=profile.profile_id,
                        reason=(
                            "no_usable_evidence"
                            if had_candidates
                            else "below_similarity_threshold"
                        ),
                    )

                return RetrievalSuccess(
                    query=request.query,
                    profile_id=profile.profile_id,
                    hits=tuple(hits[: request.top_k]),
                )

        except SQLAlchemyError:
            return RetrievalUnavailable(
                query=request.query,
                reason="database_unavailable",
            )
        except (ValueError, KeyError, TypeError):
            return RetrievalUnavailable(
                query=request.query,
                reason="invalid_index_metadata",
            )
