import subprocess
from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema

from app.config import get_settings
from app.database import Base
from app.models import IngestionRun, KnowledgeChunk, KnowledgeDocument
from app.retrieval.chunking import sha256_text
from app.retrieval.embeddings import DIMENSIONS, MODEL_NAME, EmbeddingProfile
from app.retrieval.indexing import ingest_repository
from app.retrieval.schemas import RetrievalQuery
from app.retrieval.tool import RetrievalTool
from app.retrieval.vector_index import index_active_chunks

AS_OF = date(2026, 11, 28)


def git(repository, *arguments):
    return subprocess.run(
        ["git", "-C", str(repository), *arguments],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def write_revision(
    repository,
    *,
    version="1.0.0",
    effective="2026-11-28",
    status="active",
    body="Original policy.",
):
    path = repository / "data/knowledge_base/example.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\n"
        "document_id: TF-TST-001\n"
        f'version: "{version}"\n'
        "title: Indexing example\n"
        f'effective_from: "{effective}"\n'
        f"status: {status}\n"
        "owner: Support\n"
        "source_path: data/knowledge_base/example.md\n"
        "---\n"
        f"# Example\n\n{body}\n",
        encoding="utf-8",
    )
    git(repository, "add", ".")
    git(repository, "commit", "-m", f"Write policy {version}")


@pytest.fixture
def repository(tmp_path):
    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "config", "user.name", "ResolveAI Tests")
    git(tmp_path, "config", "user.email", "tests@example.com")
    git(tmp_path, "config", "commit.gpgsign", "false")
    write_revision(tmp_path)
    return tmp_path


@pytest.fixture
def database_engine():
    url = get_settings().database_url.set(database="resolve_ai_test")
    engine = create_engine(url)
    schema = f"ingestion_test_{uuid4().hex}"
    test_engine = engine.execution_options(schema_translate_map={None: schema})
    created = False

    try:
        with engine.begin() as connection:
            connection.execute(CreateSchema(schema))
        created = True

        Base.metadata.create_all(test_engine)
        yield test_engine
    finally:
        try:
            if created:
                with engine.begin() as connection:
                    connection.execute(DropSchema(schema, cascade=True))
        finally:
            engine.dispose()


def ingest(repository, database_engine):
    return ingest_repository(
        repository,
        database_engine,
        as_of=AS_OF,
    )


def active_ids(database_engine):
    with Session(database_engine) as session:
        return set(
            session.scalars(
                select(KnowledgeChunk.chunk_id).where(
                    KnowledgeChunk.is_active.is_(True)
                )
            )
        )


def count_records(database_engine, model):
    with Session(database_engine) as session:
        return session.scalar(select(func.count()).select_from(model))


def test_repeated_ingestion_reuses_chunks(database_engine, repository):
    first = ingest(repository, database_engine)
    initial_ids = active_ids(database_engine)
    second = ingest(repository, database_engine)

    assert first["status"] == "completed"
    assert first["created_chunks"] == 1
    assert second["status"] == "completed"
    assert second["created_chunks"] == 0
    assert second["reused_chunks"] == 1
    assert active_ids(database_engine) == initial_ids
    assert count_records(database_engine, KnowledgeDocument) == 1
    assert count_records(database_engine, KnowledgeChunk) == 1
    assert count_records(database_engine, IngestionRun) == 2
    assert first["ingestion_run_id"] != second["ingestion_run_id"]


def test_new_version_retires_previous_chunks(database_engine, repository):
    ingest(repository, database_engine)
    old_ids = active_ids(database_engine)

    write_revision(repository, version="1.1.0", body="Updated policy.")
    result = ingest(repository, database_engine)
    new_ids = active_ids(database_engine)

    assert result["status"] == "completed"
    assert len(new_ids) == 1
    assert old_ids.isdisjoint(new_ids)
    assert count_records(database_engine, KnowledgeDocument) == 2
    assert count_records(database_engine, KnowledgeChunk) == 2

    with Session(database_engine) as session:
        old_chunk = session.get(KnowledgeChunk, next(iter(old_ids)))
        assert old_chunk.is_active is False
        assert "Original policy." in old_chunk.chunk_text


def test_changed_content_requires_new_version(database_engine, repository):
    ingest(repository, database_engine)
    initial_ids = active_ids(database_engine)

    write_revision(repository, body="Changed without a version bump.")
    result = ingest(repository, database_engine)

    assert result["status"] == "failed"
    assert result["published"] is False
    assert "without a version change" in result["error"]
    assert active_ids(database_engine) == initial_ids
    assert count_records(database_engine, KnowledgeDocument) == 1

    with Session(database_engine) as session:
        statuses = list(session.scalars(select(IngestionRun.status)))
        assert sorted(statuses) == ["completed", "failed"]


def test_chunking_failure_rolls_back_new_revision(database_engine, repository):
    ingest(repository, database_engine)
    initial_ids = active_ids(database_engine)

    write_revision(repository, version="1.1.0", body="x" * 7000)
    result = ingest(repository, database_engine)

    assert result["status"] == "failed"
    assert result["failed"][0]["stage"] == "chunk"
    assert active_ids(database_engine) == initial_ids
    assert count_records(database_engine, KnowledgeDocument) == 1
    assert count_records(database_engine, KnowledgeChunk) == 1


def test_empty_selection_keeps_previous_index(database_engine, repository):
    ingest(repository, database_engine)
    initial_ids = active_ids(database_engine)

    write_revision(
        repository,
        version="2.0.0",
        effective="2026-12-01",
        body="Future policy.",
    )
    result = ingest(repository, database_engine)

    assert result["status"] == "failed"
    assert result["excluded"][0]["reason"] == "future_effective_date"
    assert active_ids(database_engine) == initial_ids


def test_unrelated_commit_preserves_ids_and_updates_provenance(
    database_engine, repository
):
    first = ingest(repository, database_engine)
    initial_ids = active_ids(database_engine)

    (repository / "notes.txt").write_text("Unrelated change\n", encoding="utf-8")
    git(repository, "add", ".")
    git(repository, "commit", "-m", "Add unrelated notes")

    second = ingest(repository, database_engine)

    assert second["status"] == "completed"
    assert second["created_chunks"] == 0
    assert second["reused_chunks"] == 1
    assert first["source_commit"] != second["source_commit"]
    assert active_ids(database_engine) == initial_ids

    with Session(database_engine) as session:
        chunk = session.get(KnowledgeChunk, next(iter(initial_ids)))
        assert chunk.chunk_metadata["source_commit"] == second["source_commit"]
        assert str(chunk.last_ingestion_run_id) == second["ingestion_run_id"]

        runs = list(session.scalars(select(IngestionRun)))
        assert {run.source_commit for run in runs} == {
            first["source_commit"],
            second["source_commit"],
        }


def test_storage_failure_preserves_active_index(database_engine, repository):
    ingest(repository, database_engine)
    initial_ids = active_ids(database_engine)

    write_revision(repository, version="1.1.0", body="New policy.")

    def fail_chunk_insert(mapper, connection, target):
        raise SQLAlchemyError("Simulated storage failure")

    event.listen(KnowledgeChunk, "before_insert", fail_chunk_insert)
    try:
        result = ingest(repository, database_engine)
    finally:
        event.remove(KnowledgeChunk, "before_insert", fail_chunk_insert)

    assert result["status"] == "failed"
    assert result["published"] is False
    assert result["failed"][0]["stage"] == "persist"
    assert active_ids(database_engine) == initial_ids
    assert count_records(database_engine, KnowledgeDocument) == 1
    assert count_records(database_engine, KnowledgeChunk) == 1

    with Session(database_engine) as session:
        statuses = list(session.scalars(select(IngestionRun.status)))
        assert sorted(statuses) == ["completed", "failed"]


class LifecycleEmbedder:
    """Deterministic vectors for testing storage and retrieval behavior."""

    profile = EmbeddingProfile(MODEL_NAME, "a" * 64)

    @staticmethod
    def vector():
        return [1.0] + [0.0] * (DIMENSIONS - 1)

    def verify_model(self):
        return None

    def embed_documents(self, texts):
        return [self.vector() for _ in texts]

    def embed_query(self, text):
        return self.vector()


def retrieve_policy(database_engine):
    return RetrievalTool(database_engine, LifecycleEmbedder()).retrieve(
        RetrievalQuery(
            query="What is the current policy?",
            top_k=5,
            min_similarity=0.5,
        )
    )


def publish_policy(repository, database_engine):
    result = ingest(repository, database_engine)
    assert result["status"] == "completed"
    index_active_chunks(database_engine, LifecycleEmbedder())
    return result


def test_replacement_returns_only_new_evidence_and_provenance(
    database_engine, repository
):
    first_run = publish_policy(repository, database_engine)
    first = retrieve_policy(database_engine)

    assert first.status == "ok"
    assert len(first.hits) == 1
    old_hit = first.hits[0]
    assert "Original policy." in old_hit.text

    write_revision(
        repository,
        version="1.1.0",
        body="Updated policy replaces the original policy.",
    )
    second_run = ingest(repository, database_engine)
    assert second_run["status"] == "completed"

    # New active chunks must not silently reuse old-version embeddings.
    pending = retrieve_policy(database_engine)
    assert pending.status == "unavailable"
    assert pending.reason == "index_not_ready"
    assert pending.hits == ()

    index_active_chunks(database_engine, LifecycleEmbedder())
    result = retrieve_policy(database_engine)

    assert result.status == "ok"
    assert len(result.hits) == 1

    hit = result.hits[0]
    citation = hit.citation

    assert "Updated policy replaces the original policy." in hit.text
    assert "Original policy." not in hit.text
    assert citation.chunk_id != old_hit.citation.chunk_id
    assert citation.document_id == "TF-TST-001"
    assert citation.document_version == "1.1.0"
    assert citation.title == "Indexing example"
    assert citation.section_path == ("Example",)
    assert citation.source_path == "data/knowledge_base/example.md"
    assert citation.source_commit == second_run["source_commit"]
    assert citation.source_commit != first_run["source_commit"]
    assert citation.chunk_sha256 == sha256_text(hit.text)
    assert str(citation.ingestion_run_id) == second_run["ingestion_run_id"]
    assert citation.ingested_at.utcoffset().total_seconds() == 0
    assert citation.source_url == (
        "https://github.com/parmisu/resolve-ai/blob/"
        f"{second_run['source_commit']}/data/knowledge_base/example.md"
    )

    with Session(database_engine) as session:
        current = session.get(KnowledgeChunk, citation.chunk_id)
        document = session.get(KnowledgeDocument, current.document_revision_id)
        retired = session.get(KnowledgeChunk, old_hit.citation.chunk_id)

        assert current.is_active is True
        assert retired.is_active is False
        assert citation.document_sha256 == document.document_sha256
        assert citation.ingested_at == current.ingested_at
        assert citation.ingestion_run_id == current.last_ingestion_run_id


def test_rejected_replacement_keeps_previous_evidence_retrievable(
    database_engine, repository
):
    publish_policy(repository, database_engine)
    before = retrieve_policy(database_engine)
    assert before.status == "ok"

    # Same version with different content must not replace published evidence.
    write_revision(
        repository,
        body="Unauthorized replacement without a version bump.",
    )
    failed = ingest(repository, database_engine)

    assert failed["status"] == "failed"
    assert failed["published"] is False

    after = retrieve_policy(database_engine)
    assert after.status == "ok"
    assert after.hits == before.hits
    assert "Unauthorized replacement" not in after.hits[0].text


def test_reingestion_reuses_embeddings_and_refreshes_citations(
    database_engine, repository
):
    first_run = publish_policy(repository, database_engine)
    before = retrieve_policy(database_engine)
    assert before.status == "ok"

    (repository / "notes.txt").write_text(
        "Unrelated repository update.\n",
        encoding="utf-8",
    )
    git(repository, "add", ".")
    git(repository, "commit", "-m", "Update unrelated notes")

    second_run = ingest(repository, database_engine)
    assert second_run["status"] == "completed"

    indexed = index_active_chunks(database_engine, LifecycleEmbedder())
    after = retrieve_policy(database_engine)

    assert indexed.created_embeddings == 0
    assert indexed.reused_embeddings == 1
    assert after.status == "ok"
    assert len(after.hits) == 1

    old_hit = before.hits[0]
    new_hit = after.hits[0]

    assert new_hit.text == old_hit.text
    assert new_hit.citation.chunk_id == old_hit.citation.chunk_id
    assert new_hit.citation.chunk_sha256 == old_hit.citation.chunk_sha256
    assert new_hit.citation.source_commit == second_run["source_commit"]
    assert new_hit.citation.source_commit != first_run["source_commit"]
    assert str(new_hit.citation.ingestion_run_id) == second_run["ingestion_run_id"]
    assert new_hit.citation.ingestion_run_id != old_hit.citation.ingestion_run_id
