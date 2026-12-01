import hashlib
import json
from copy import deepcopy
from unittest.mock import Mock

import pytest

from app.retrieval import evaluate
from app.retrieval.chunking import sha256_text
from app.retrieval.schemas import (
    Citation,
    RetrievalEmpty,
    RetrievalHit,
    RetrievalSuccess,
    RetrievalUnavailable,
)

TEXT = "## Available plans\n\nThe Team plan costs $39 per month.\n"
PROFILE_ID = "d" * 64
LABEL = {
    "document_id": "TF-SUB-001",
    "document_version": "1.0.0",
    "section_path": [
        "TaskFlow Subscription Plans",
        "Available plans",
    ],
}


def make_case():
    return {
        "id": "RQ-001",
        "query": "How much does the Team plan cost?",
        "kind": "answerable",
        "group": "pricing",
        "relevant_sections": [deepcopy(LABEL)],
        "note": "Synthetic runner test.",
    }


def write_dataset(tmp_path, rows):
    path = tmp_path / "queries.jsonl"
    path.write_text(
        "".join(json.dumps(row) + "\n" for row in rows),
        encoding="utf-8",
    )
    return path


@pytest.fixture
def citation():
    return Citation(
        document_id="TF-SUB-001",
        title="TaskFlow Subscription Plans",
        document_version="1.0.0",
        source_path="data/knowledge_base/subscription-plans.md",
        source_commit="a" * 40,
        document_sha256="b" * 64,
        section_path=(
            "TaskFlow Subscription Plans",
            "Available plans",
        ),
        section_anchor="heading-0002",
        chunk_id="c" * 64,
        chunk_sha256=sha256_text(TEXT),
        body_char_start=0,
        body_char_end=len(TEXT),
        ingestion_run_id="00000000-0000-0000-0000-000000000001",
        ingested_at="2026-11-28T00:00:00Z",
    )


def test_load_cases_preserves_labels_and_hashes_exact_file(tmp_path):
    answerable = make_case()
    answerable["query"] = "  How much does the Team plan cost?  "
    control = {
        **make_case(),
        "id": "RQ-002",
        "query": "How do I bake bread?",
        "kind": "out_of_scope",
        "relevant_sections": [],
    }
    path = write_dataset(tmp_path, [answerable, control])

    cases, digest = evaluate.load_cases(path)

    assert len(cases) == 2
    assert cases[0]["query"] == answerable["query"].strip()
    assert cases[0]["relevant_sections"] == [LABEL]
    assert cases[1]["relevant_sections"] == []
    assert digest == hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize("duplicate", ["id", "query"])
def test_load_cases_rejects_duplicates(tmp_path, duplicate):
    first = make_case()
    second = {
        **make_case(),
        "id": "RQ-002",
        "query": "Where are invoices available?",
    }

    if duplicate == "id":
        second["id"] = first["id"]
    else:
        second["query"] = f"  {first['query'].upper()}  "

    path = write_dataset(tmp_path, [first, second])

    with pytest.raises(ValueError, match="Duplicate"):
        evaluate.load_cases(path)


@pytest.mark.parametrize(
    "problem",
    [
        "unknown_kind",
        "answerable_without_labels",
        "control_with_labels",
        "invalid_section_path",
    ],
)
def test_load_cases_rejects_invalid_labels_and_kinds(tmp_path, problem):
    row = make_case()

    if problem == "unknown_kind":
        row["kind"] = "unexpected"
    elif problem == "answerable_without_labels":
        row["relevant_sections"] = []
    elif problem == "control_with_labels":
        row["kind"] = "undocumented"
    else:
        row["relevant_sections"][0]["section_path"] = "Available plans"

    path = write_dataset(tmp_path, [row])

    with pytest.raises(ValueError):
        evaluate.load_cases(path)


def test_load_cases_rejects_empty_dataset(tmp_path):
    path = write_dataset(tmp_path, [])

    with pytest.raises(ValueError, match="no queries"):
        evaluate.load_cases(path)


def mock_corpus(monkeypatch, citation):
    session = Mock()
    chunk = object()
    document = object()
    session.execute.return_value.all.return_value = [(chunk, document)]

    builder = Mock(return_value=citation)
    monkeypatch.setattr(evaluate, "build_citation", builder)
    return session, builder, chunk, document


def test_inspect_corpus_validates_and_records_source_metadata(monkeypatch, citation):
    session, builder, chunk, document = mock_corpus(monkeypatch, citation)

    corpus = evaluate.inspect_corpus(session, [make_case()])

    builder.assert_called_once_with(chunk, document)
    assert corpus == [citation.model_dump(mode="json")]
    assert corpus[0]["source_commit"] == "a" * 40
    assert corpus[0]["source_url"].endswith(
        "/data/knowledge_base/subscription-plans.md"
    )


def test_inspect_corpus_rejects_missing_labeled_version(monkeypatch, citation):
    session, _, _, _ = mock_corpus(monkeypatch, citation)
    case = make_case()
    case["relevant_sections"][0]["document_version"] = "2.0.0"

    with pytest.raises(ValueError, match="Dataset/index mismatch") as exc:
        evaluate.inspect_corpus(session, [case])

    assert "RQ-001" in str(exc.value)
    assert "2.0.0" in str(exc.value)


def test_inspect_corpus_rejects_empty_index():
    session = Mock()
    session.execute.return_value.all.return_value = []

    with pytest.raises(ValueError, match="No active corpus"):
        evaluate.inspect_corpus(session, [make_case()])


def test_inspect_corpus_does_not_ignore_invalid_provenance(monkeypatch, citation):
    session, builder, _, _ = mock_corpus(monkeypatch, citation)
    builder.side_effect = ValueError("Citation metadata is inconsistent.")

    with pytest.raises(ValueError, match="inconsistent"):
        evaluate.inspect_corpus(session, [make_case()])


@pytest.mark.parametrize("status", ["ok", "empty", "unavailable"])
def test_evaluate_cases_runs_once_and_records_outcomes(citation, status):
    case = make_case()
    query = case["query"]

    if status == "ok":
        outcome = RetrievalSuccess(
            query=query,
            profile_id=PROFILE_ID,
            hits=(
                RetrievalHit(
                    text=TEXT,
                    similarity=0.8,
                    citation=citation,
                    ranking_score=0.03,
                ),
            ),
        )
    elif status == "empty":
        outcome = RetrievalEmpty(
            query=query,
            profile_id=PROFILE_ID,
            reason="below_similarity_threshold",
        )
    else:
        outcome = RetrievalUnavailable(
            query=query,
            reason="database_unavailable",
        )

    tool = Mock()
    tool.retrieve.return_value = outcome

    results = evaluate.evaluate_cases(
        tool,
        [case],
        min_similarity=0.5,
    )

    tool.retrieve.assert_called_once()
    request = tool.retrieve.call_args.args[0]
    assert request.query == query
    assert request.top_k == 5
    assert request.min_similarity == 0.5

    assert len(results) == 1
    result = results[0]
    assert result["case"] == case
    assert result["retrieval"] == outcome.model_dump(mode="json")
    assert result["score"]["status"] == status

    for cutoff in ("1", "3", "5"):
        metrics = result["score"]["metrics"][cutoff]

        if status == "ok":
            assert metrics["recall"] == 1.0
            assert metrics["complete"] is True
            assert result["missing_sections"][cutoff] == []
        else:
            assert metrics["recall"] == 0.0
            assert metrics["complete"] is False
            assert result["missing_sections"][cutoff] == [LABEL]

    if status != "ok":
        assert result["retrieval"]["reason"] == outcome.reason
