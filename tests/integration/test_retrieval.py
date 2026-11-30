from datetime import datetime, timezone
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, delete
from sqlalchemy.exc import SQLAlchemyError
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
from app.retrieval.chunking import canonical_json, sha256_text
from app.retrieval.embeddings import (
    DIMENSIONS,
    MODEL_NAME,
    EmbeddingError,
    EmbeddingProfile,
    document_input_sha256,
)
from app.retrieval.schemas import RetrievalQuery
from app.retrieval.tool import RetrievalTool

PROFILE = EmbeddingProfile(MODEL_NAME, "a" * 64)


def unit_vector(axis=0):
    vector = [0.0] * DIMENSIONS
    vector[axis] = 1.0
    return vector


class FakeQueryEmbedder:
    def __init__(self, *, fail=False):
        self.profile = PROFILE
        self.fail = fail
        self.calls = []

    def embed_query(self, text):
        self.calls.append(text)
        if self.fail:
            raise EmbeddingError("Simulated embedding failure.")
        return unit_vector()


@pytest.fixture
def database_engine():
    url = get_settings().database_url.set(database="resolve_ai_test")
    engine = create_engine(url)
    schema = f"retrieval_test_{uuid4().hex}"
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
def seed_index(database_engine):
    def seed(texts, *, vector_axis=0):
        now = datetime.now(timezone.utc)
        commit = "b" * 40
        path = "data/knowledge_base/test.md"
        document_hash = sha256_text("\n".join(texts))
        chunk_ids = []

        with Session(database_engine) as session, session.begin():
            run = IngestionRun(
                id=uuid4(),
                source_commit=commit,
                status="completed",
                completed_at=now,
                manifest={},
            )
            document = KnowledgeDocument(
                id=uuid4(),
                document_id="TF-TST-001",
                document_version="1.0.0",
                document_sha256=document_hash,
                source_path=path,
                first_source_commit=commit,
            )
            session.add_all([run, document])
            session.flush()

            offset = 0
            for index, content in enumerate(texts):
                identity = {
                    "metadata_schema_version": 1,
                    "document_id": document.document_id,
                    "document_version": document.document_version,
                    "document_sha256": document_hash,
                    "normalization_version": "markdown-body-v1",
                    "chunker_version": "markdown-sections-v1",
                    "chunker_config_json": canonical_json(
                        {
                            "strategy": "one-chunk-per-section",
                            "max_section_chars": 6000,
                            "overlap_chars": 0,
                        }
                    ),
                    "section_anchor": f"heading-{index + 1:04d}",
                    "chunk_index": index,
                    "body_char_start": offset,
                    "body_char_end": offset + len(content),
                    "chunk_sha256": sha256_text(content),
                }
                chunk_id = sha256_text(canonical_json(identity))
                metadata = {
                    **identity,
                    "chunk_id": chunk_id,
                    "title": "TaskFlow Test Guide",
                    "effective_from": "2026-11-28",
                    "document_status": "active",
                    "source_path": path,
                    "source_commit": commit,
                    "section_path": ["TaskFlow Test Guide"],
                    "ingestion_run_id": str(run.id),
                    "ingested_at": now.isoformat(),
                }

                session.add(
                    KnowledgeChunk(
                        chunk_id=chunk_id,
                        document_revision_id=document.id,
                        chunk_text=content,
                        chunk_metadata=metadata,
                        is_active=True,
                        last_ingestion_run_id=run.id,
                        ingested_at=now,
                    )
                )
                session.flush()
                session.add(
                    KnowledgeEmbedding(
                        chunk_id=chunk_id,
                        profile_id=PROFILE.profile_id,
                        model_name=PROFILE.model_name,
                        model_digest=PROFILE.model_digest,
                        input_sha256=document_input_sha256(content),
                        embedding=unit_vector(vector_axis),
                    )
                )
                chunk_ids.append(chunk_id)
                offset += len(content) + 1

        return chunk_ids

    return seed


def retrieve(database_engine, **kwargs):
    return RetrievalTool(database_engine, FakeQueryEmbedder()).retrieve(
        RetrievalQuery(query="What does the Team plan include?", **kwargs)
    )


def test_success_returns_exact_evidence_and_immutable_citation(
    database_engine, seed_index
):
    content = "## Team plan\n\nThe Team plan includes 15 members.\n"
    chunk_ids = seed_index([content])

    result = retrieve(database_engine)

    assert result.status == "ok"
    assert result.profile_id == PROFILE.profile_id
    assert len(result.hits) == 1

    hit = result.hits[0]
    assert hit.text == content
    assert hit.similarity == pytest.approx(1.0)
    assert hit.ranking_score > 0
    assert hit.citation.chunk_id == chunk_ids[0]
    assert hit.citation.chunk_sha256 == sha256_text(content)
    assert hit.citation.source_url == (
        "https://github.com/parmisu/resolve-ai/blob/"
        + "b" * 40
        + "/data/knowledge_base/test.md"
    )


def test_top_k_and_ties_are_deterministic(database_engine, seed_index):
    chunk_ids = seed_index(
        ["## Team plan\n\nThe Team plan includes shared projects.\n"] * 3
    )

    first = retrieve(database_engine, top_k=2)
    second = retrieve(database_engine, top_k=2)

    assert first.status == second.status == "ok"
    expected = sorted(chunk_ids)[:2]
    assert [hit.citation.chunk_id for hit in first.hits] == expected
    assert [hit.citation.chunk_id for hit in second.hits] == expected


def test_no_active_documents_returns_empty(database_engine):
    result = retrieve(database_engine)

    assert result.status == "empty"
    assert result.reason == "no_active_documents"
    assert result.hits == ()


def test_inactive_chunks_are_excluded(database_engine, seed_index):
    chunk_ids = seed_index(
        [
            "## Team plan\n\nThe Team plan includes shared projects.",
            "## Retired plan\n\nOld plan information.",
        ]
    )
    with Session(database_engine) as session, session.begin():
        session.get(KnowledgeChunk, chunk_ids[1]).is_active = False
        session.execute(
            delete(KnowledgeEmbedding).where(
                KnowledgeEmbedding.chunk_id == chunk_ids[1]
            )
        )

    result = retrieve(database_engine)

    assert result.status == "ok"
    assert [hit.citation.chunk_id for hit in result.hits] == [chunk_ids[0]]


def test_below_threshold_returns_empty(database_engine, seed_index):
    seed_index(
        ["## Team plan\n\nThe Team plan includes shared projects."],
        vector_axis=1,
    )

    result = retrieve(database_engine, min_similarity=0.5)

    assert result.status == "empty"
    assert result.reason == "below_similarity_threshold"


def test_heading_only_results_return_no_usable_evidence(database_engine, seed_index):
    seed_index(["# Team plan\n\n"])

    result = retrieve(database_engine)

    assert result.status == "empty"
    assert result.reason == "no_usable_evidence"


@pytest.mark.parametrize("wrong_profile", [False, True])
def test_missing_current_profile_embeddings_fail_closed(
    database_engine, seed_index, wrong_profile
):
    chunk_ids = seed_index(
        [
            "## Team plan\n\nThe Team plan includes shared projects.",
            "## Billing\n\nPlans are billed monthly.",
        ]
    )

    with Session(database_engine) as session, session.begin():
        row = session.get(KnowledgeEmbedding, (chunk_ids[1], PROFILE.profile_id))
        if wrong_profile:
            row.profile_id = "f" * 64
        else:
            session.delete(row)

    result = retrieve(database_engine)

    assert result.status == "unavailable"
    assert result.reason == "index_not_ready"
    assert result.hits == ()


@pytest.mark.parametrize("corruption", ["text", "source_path", "input_hash"])
def test_corrupted_evidence_is_not_returned(database_engine, seed_index, corruption):
    chunk_ids = seed_index(["## Team plan\n\nThe Team plan includes shared projects."])

    with Session(database_engine) as session, session.begin():
        chunk = session.get(KnowledgeChunk, chunk_ids[0])
        embedding = session.get(KnowledgeEmbedding, (chunk_ids[0], PROFILE.profile_id))

        if corruption == "text":
            chunk.chunk_text = "Changed content without updated provenance."
            embedding.input_sha256 = document_input_sha256(chunk.chunk_text)
        elif corruption == "source_path":
            chunk.chunk_metadata = {
                **chunk.chunk_metadata,
                "source_path": "../private.md",
            }
        else:
            embedding.input_sha256 = "0" * 64

    result = retrieve(database_engine)

    assert result.status == "unavailable"
    assert result.reason == "invalid_index_metadata"
    assert result.hits == ()


def test_embedding_failure_is_unavailable_not_empty(database_engine):
    result = RetrievalTool(database_engine, FakeQueryEmbedder(fail=True)).retrieve(
        RetrievalQuery(query="Team plan")
    )

    assert result.status == "unavailable"
    assert result.reason == "embedding_unavailable"


def test_invalid_input_is_rejected_before_embedding(database_engine):
    embedder = FakeQueryEmbedder()
    tool = RetrievalTool(database_engine, embedder)

    with pytest.raises(ValidationError):
        tool.retrieve({"query": "   "})

    assert embedder.calls == []


def test_database_failure_is_unavailable_not_empty(database_engine, monkeypatch):
    def unavailable_session(*args, **kwargs):
        raise SQLAlchemyError("Simulated database failure.")

    monkeypatch.setattr(
        "app.retrieval.tool.Session",
        unavailable_session,
    )

    result = retrieve(database_engine)

    assert result.status == "unavailable"
    assert result.reason == "database_unavailable"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("document_id", "TF-TST-999"),
        ("document_version", "9.0.0"),
        ("document_sha256", "0" * 64),
        ("chunk_id", "0" * 64),
        ("chunk_sha256", "0" * 64),
        ("body_char_end", 9999),
        ("ingestion_run_id", str(uuid4())),
        ("ingested_at", "2000-01-01T00:00:00Z"),
    ],
)
def test_inconsistent_citation_fields_fail_closed(
    database_engine, seed_index, field, value
):
    chunk_ids = seed_index(["## Team plan\n\nThe Team plan includes 15 members.\n"])

    with Session(database_engine) as session, session.begin():
        chunk = session.get(KnowledgeChunk, chunk_ids[0])
        chunk.chunk_metadata = {
            **chunk.chunk_metadata,
            field: value,
        }

    result = retrieve(database_engine)

    assert result.status == "unavailable"
    assert result.reason == "invalid_index_metadata"
    assert result.hits == ()


def test_missing_source_metadata_fails_closed(database_engine, seed_index):
    chunk_ids = seed_index(["## Team plan\n\nThe Team plan includes 15 members.\n"])

    with Session(database_engine) as session, session.begin():
        chunk = session.get(KnowledgeChunk, chunk_ids[0])
        metadata = dict(chunk.chunk_metadata)
        del metadata["source_commit"]
        chunk.chunk_metadata = metadata

    result = retrieve(database_engine)

    assert result.status == "unavailable"
    assert result.reason == "invalid_index_metadata"
    assert result.hits == ()


def test_exact_plan_evidence_ranks_above_unrelated_content(database_engine, seed_index):
    texts = [
        "## Workspace roles\n\nOwners manage invitations and permissions.\n",
        "## Team plan\n\nThe Team plan includes 15 members and 50 active projects.\n",
        "## Troubleshooting\n\nRefresh your browser if the page stops loading.\n",
    ]
    chunk_ids = seed_index(texts)

    # Equal vectors isolate lexical ranking from embedding-model behavior.
    result = retrieve(database_engine, top_k=1)

    assert result.status == "ok"
    assert len(result.hits) == 1
    assert result.hits[0].citation.chunk_id == chunk_ids[1]
    assert result.hits[0].text == texts[1]


def test_keyword_match_cannot_bypass_similarity_threshold(database_engine, seed_index):
    seed_index(
        ["## Team plan\n\nThe Team plan includes 15 members.\n"],
        vector_axis=1,
    )

    result = retrieve(database_engine, min_similarity=0.5)

    assert result.status == "empty"
    assert result.reason == "below_similarity_threshold"
    assert result.hits == ()


def test_heading_only_candidate_does_not_hide_usable_evidence(
    database_engine, seed_index
):
    chunk_ids = seed_index(
        [
            "# Team plan\n\n",
            "## Team plan details\n\nThe Team plan includes 15 members.\n",
        ]
    )

    result = retrieve(database_engine, top_k=1)

    assert result.status == "ok"
    assert len(result.hits) == 1
    assert result.hits[0].citation.chunk_id == chunk_ids[1]
