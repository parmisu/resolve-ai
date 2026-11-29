from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema

from app.config import get_settings
from app.database import Base
from app.models.embedding import KnowledgeEmbedding
from app.models.knowledge import (
    IngestionRun,
    KnowledgeChunk,
    KnowledgeDocument,
)
from app.retrieval.embeddings import (
    DIMENSIONS,
    MODEL_NAME,
    EmbeddingError,
    EmbeddingProfile,
)
from app.retrieval.vector_index import index_active_chunks


class FakeEmbedder:
    """Deterministic embeddings without an Ollama server."""

    def __init__(self, *, digest="a" * 64, fail_on_call=None):
        self.profile = EmbeddingProfile(MODEL_NAME, digest)
        self.fail_on_call = fail_on_call
        self.calls = []

    def verify_model(self):
        pass

    def embed_documents(self, texts):
        self.calls.append(list(texts))
        if len(self.calls) == self.fail_on_call:
            raise EmbeddingError("Simulated embedding failure.")
        return [[1.0] + [0.0] * (DIMENSIONS - 1) for _ in texts]


@pytest.fixture
def database_engine():
    url = get_settings().database_url.set(database="resolve_ai_test")
    engine = create_engine(url)
    schema = f"embedding_test_{uuid4().hex}"
    test_engine = engine.execution_options(schema_translate_map={None: schema})

    with engine.begin() as connection:
        connection.execute(CreateSchema(schema))

    try:
        Base.metadata.create_all(test_engine)
        yield test_engine
    finally:
        with engine.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True))
        engine.dispose()


@pytest.fixture
def active_chunks(database_engine):
    now = datetime.now(timezone.utc)
    chunk_ids = [f"{number:064x}" for number in (1, 2)]

    with Session(database_engine) as session, session.begin():
        run = IngestionRun(
            id=uuid4(),
            source_commit="a" * 40,
            status="completed",
            completed_at=now,
            manifest={},
        )
        document = KnowledgeDocument(
            id=uuid4(),
            document_id="TF-TST-001",
            document_version="1.0.0",
            document_sha256="b" * 64,
            source_path="data/knowledge_base/test.md",
            first_source_commit="a" * 40,
        )
        session.add_all([run, document])
        session.flush()

        for index, chunk_id in enumerate(chunk_ids):
            session.add(
                KnowledgeChunk(
                    chunk_id=chunk_id,
                    document_revision_id=document.id,
                    chunk_text=f"TaskFlow test section {index + 1}.",
                    chunk_metadata={},
                    is_active=True,
                    last_ingestion_run_id=run.id,
                    ingested_at=now,
                )
            )

    return chunk_ids


def embedding_count(database_engine):
    with Session(database_engine) as session:
        return session.scalar(select(func.count()).select_from(KnowledgeEmbedding))


def test_second_run_reuses_persisted_vectors(database_engine, active_chunks):
    first_embedder = FakeEmbedder()
    first = index_active_chunks(database_engine, first_embedder)

    with Session(database_engine) as session:
        original_times = {
            row.chunk_id: row.created_at
            for row in session.scalars(select(KnowledgeEmbedding))
        }

    second_embedder = FakeEmbedder()
    second = index_active_chunks(database_engine, second_embedder)

    assert first.active_chunks == len(active_chunks)
    assert first.created_embeddings == 2
    assert first.reused_embeddings == 0
    assert second.created_embeddings == 0
    assert second.reused_embeddings == 2
    assert second_embedder.calls == []
    assert embedding_count(database_engine) == 2

    with Session(database_engine) as session:
        rows = list(session.scalars(select(KnowledgeEmbedding)))
        for row in rows:
            assert row.created_at == original_times[row.chunk_id]
            assert len(row.embedding) == DIMENSIONS
            assert float(row.embedding[0]) == pytest.approx(1.0)


def test_new_model_revision_gets_separate_embeddings(database_engine, active_chunks):
    first = index_active_chunks(database_engine, FakeEmbedder())
    second = index_active_chunks(database_engine, FakeEmbedder(digest="b" * 64))

    assert first.profile_id != second.profile_id
    assert second.created_embeddings == 2
    assert second.reused_embeddings == 0
    assert embedding_count(database_engine) == 4


def test_later_batch_failure_rolls_back_earlier_batch(database_engine, active_chunks):
    embedder = FakeEmbedder(fail_on_call=2)

    with pytest.raises(EmbeddingError, match="Simulated"):
        index_active_chunks(database_engine, embedder, batch_size=1)

    assert len(embedder.calls) == 2
    assert embedding_count(database_engine) == 0

    retry = index_active_chunks(database_engine, FakeEmbedder())
    assert retry.created_embeddings == 2


def test_failed_new_profile_preserves_existing_vectors(database_engine, active_chunks):
    original = index_active_chunks(database_engine, FakeEmbedder())

    with pytest.raises(EmbeddingError, match="Simulated"):
        index_active_chunks(
            database_engine,
            FakeEmbedder(digest="b" * 64, fail_on_call=2),
            batch_size=1,
        )

    assert embedding_count(database_engine) == 2
    with Session(database_engine) as session:
        profiles = set(session.scalars(select(KnowledgeEmbedding.profile_id)))
    assert profiles == {original.profile_id}


def test_only_active_chunks_are_indexed(database_engine, active_chunks):
    with Session(database_engine) as session, session.begin():
        chunk = session.get(KnowledgeChunk, active_chunks[1])
        chunk.is_active = False

    result = index_active_chunks(database_engine, FakeEmbedder())

    assert result.active_chunks == 1
    assert result.created_embeddings == 1

    with Session(database_engine) as session:
        stored_ids = list(session.scalars(select(KnowledgeEmbedding.chunk_id)))
    assert stored_ids == [active_chunks[0]]


def test_empty_snapshot_is_rejected(database_engine):
    embedder = FakeEmbedder()

    with pytest.raises(EmbeddingError, match="No active knowledge chunks"):
        index_active_chunks(database_engine, embedder)

    assert embedder.calls == []
    assert embedding_count(database_engine) == 0


def test_conflicting_stored_metadata_is_rejected(database_engine, active_chunks):
    embedder = FakeEmbedder()
    index_active_chunks(database_engine, embedder)

    with Session(database_engine) as session, session.begin():
        row = session.get(
            KnowledgeEmbedding,
            (active_chunks[0], embedder.profile.profile_id),
        )
        row.input_sha256 = "0" * 64

    retry_embedder = FakeEmbedder()
    with pytest.raises(EmbeddingError, match="conflicts"):
        index_active_chunks(database_engine, retry_embedder)

    assert retry_embedder.calls == []
    assert embedding_count(database_engine) == 2
