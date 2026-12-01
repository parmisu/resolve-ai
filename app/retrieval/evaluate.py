"""Evaluate section-level retrieval against a labeled development set."""

import argparse
import hashlib
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import engine
from app.models.knowledge import KnowledgeChunk, KnowledgeDocument
from app.retrieval.embeddings import EmbeddingError, OllamaEmbedder
from app.retrieval.evaluation_metrics import score_sections, summarize_scores
from app.retrieval.schemas import RetrievalQuery
from app.retrieval.tool import RetrievalTool, build_citation
from app.retrieval.vector_index import INGESTION_LOCK_ID

ROOT = Path(__file__).resolve().parents[2]
KINDS = {
    "answerable",
    "out_of_scope",
    "undocumented",
    "account_specific",
}


def section_key(value):
    """Accept a label dictionary or a validated Citation."""
    if isinstance(value, dict):
        return (
            value["document_id"],
            value["document_version"],
            tuple(value["section_path"]),
        )

    return (
        value.document_id,
        value.document_version,
        tuple(value.section_path),
    )


def load_cases(path):
    raw = path.read_bytes()
    cases = []
    seen_ids = set()
    seen_queries = set()

    for line_number, line in enumerate(raw.decode("utf-8").splitlines(), 1):
        if not line.strip():
            continue

        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError(f"Line {line_number}: expected a JSON object.")

        case_id = row.get("id")
        if not isinstance(case_id, str) or not case_id.strip():
            raise ValueError(f"Line {line_number}: missing query ID.")
        if case_id in seen_ids:
            raise ValueError(f"Duplicate query ID: {case_id}")
        seen_ids.add(case_id)

        query = RetrievalQuery(query=row.get("query")).query
        if query.casefold() in seen_queries:
            raise ValueError(f"Duplicate query text: {case_id}")
        seen_queries.add(query.casefold())

        if row.get("kind") not in KINDS:
            raise ValueError(f"{case_id}: unknown query kind.")

        labels = row.get("relevant_sections")
        if not isinstance(labels, list):
            raise ValueError(f"{case_id}: expected a list of labels.")
        if bool(labels) != (row["kind"] == "answerable"):
            raise ValueError(f"{case_id}: labels do not match query kind.")

        keys = []
        for label in labels:
            if not isinstance(label, dict):
                raise ValueError(f"{case_id}: invalid label.")

            for field in ("document_id", "document_version"):
                value = label.get(field)
                if not isinstance(value, str) or not value.strip():
                    raise ValueError(f"{case_id}: invalid {field}.")

            path_parts = label.get("section_path")
            if (
                not isinstance(path_parts, list)
                or not path_parts
                or any(
                    not isinstance(part, str) or not part.strip() for part in path_parts
                )
            ):
                raise ValueError(f"{case_id}: invalid section path.")

            keys.append(section_key(label))

        if len(keys) != len(set(keys)):
            raise ValueError(f"{case_id}: duplicate section labels.")

        cases.append({**row, "query": query})

    if not cases:
        raise ValueError("Dataset contains no queries.")

    return cases, hashlib.sha256(raw).hexdigest()


def git_output(*arguments):
    return subprocess.run(
        ["git", "-C", str(ROOT), *arguments],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def application_hash():
    """Fingerprint Python source, including uncommitted application changes."""
    digest = hashlib.sha256()
    for path in sorted((ROOT / "app").rglob("*.py")):
        digest.update(path.relative_to(ROOT).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def inspect_corpus(session, cases):
    rows = session.execute(
        select(KnowledgeChunk, KnowledgeDocument)
        .join(
            KnowledgeDocument,
            KnowledgeDocument.id == KnowledgeChunk.document_revision_id,
        )
        .where(KnowledgeChunk.is_active.is_(True))
        .order_by(KnowledgeChunk.chunk_id)
    ).all()

    if not rows:
        raise ValueError("No active corpus. Run document ingestion first.")

    citations = [build_citation(chunk, document) for chunk, document in rows]
    available = {section_key(citation) for citation in citations}

    missing = []
    for case in cases:
        for label in case["relevant_sections"]:
            if section_key(label) not in available:
                missing.append({"query_id": case["id"], "missing_section": label})

    if missing:
        raise ValueError(
            "Dataset/index mismatch; no metrics were calculated:\n"
            + json.dumps(missing, indent=2)
        )

    return [citation.model_dump(mode="json") for citation in citations]


def evaluate_cases(tool, cases, *, min_similarity):
    results = []

    for position, case in enumerate(cases, 1):
        print(
            f"[{position}/{len(cases)}] {case['id']}: {case['query']}",
            flush=True,
        )

        outcome = tool.retrieve(
            RetrievalQuery(
                query=case["query"],
                top_k=5,
                min_similarity=min_similarity,
            )
        )
        expected = [section_key(label) for label in case["relevant_sections"]]
        retrieved = [section_key(hit.citation) for hit in outcome.hits]

        score = score_sections(
            expected,
            retrieved,
            status=outcome.status,
        )

        missing = {}
        for k in (1, 3, 5):
            returned = set(retrieved[:k])
            missing[str(k)] = [
                label
                for label in case["relevant_sections"]
                if section_key(label) not in returned
            ]

        results.append(
            {
                "case": case,
                "score": score,
                "missing_sections": missing,
                "retrieval": outcome.model_dump(mode="json"),
            }
        )
        print(
            f"  status={outcome.status} recall@5={score['metrics']['5']['recall']}",
            flush=True,
        )

    return results


def main():
    parser = argparse.ArgumentParser(
        description="Measure TaskFlow retrieval on labeled queries."
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        default=ROOT / "evaluation/retrieval/queries.v1.jsonl",
    )
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="New JSON report path; existing files are not overwritten.",
    )
    parser.add_argument("--min-similarity", type=float, default=0.5)
    parser.add_argument(
        "--ollama-url",
        default="http://127.0.0.1:11434",
    )
    args = parser.parse_args()

    try:
        if args.output.exists():
            raise ValueError("Output already exists; choose a new report path.")

        # Reuse the production query validator for threshold constraints.
        RetrievalQuery(
            query="Evaluation configuration",
            top_k=5,
            min_similarity=args.min_similarity,
        )
        cases, dataset_hash = load_cases(args.dataset)
        started_at = datetime.now(timezone.utc)
        app_hash = application_hash()
        application_commit = git_output("rev-parse", "HEAD")
        dirty = bool(git_output("status", "--porcelain", "--untracked-files=normal"))

        with httpx.Client(
            base_url=args.ollama_url,
            timeout=120.0,
            trust_env=False,
        ) as client:
            embedder = OllamaEmbedder(client)
            tool = RetrievalTool(engine, embedder)

            # Keep the corpus stable throughout preflight and all queries.
            # RetrievalTool's separate sessions also acquire shared locks.
            with Session(engine) as session, session.begin():
                session.execute(
                    text("SELECT pg_advisory_xact_lock_shared(:lock_id)"),
                    {"lock_id": INGESTION_LOCK_ID},
                )
                corpus = inspect_corpus(session, cases)
                results = evaluate_cases(
                    tool,
                    cases,
                    min_similarity=args.min_similarity,
                )

        if application_hash() != app_hash:
            raise ValueError("Application source changed during evaluation; rerun.")

        summary = summarize_scores([result["score"] for result in results])
        report = {
            "report_schema_version": 1,
            "evaluation_type": "development_set",
            "started_at": started_at.isoformat(),
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "dataset_sha256": dataset_hash,
            "application_commit": application_commit,
            "application_python_sha256": app_hash,
            "working_tree_dirty": dirty,
            "profile_id": embedder.profile.profile_id,
            "model_name": embedder.profile.model_name,
            "model_digest": embedder.profile.model_digest,
            "top_k": 5,
            "min_similarity": args.min_similarity,
            "source_commits": sorted(
                {citation["source_commit"] for citation in corpus}
            ),
            "active_corpus": corpus,
            "summary": summary,
            "results": results,
        }

        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf-8") as output:
            output.write(json.dumps(report, indent=2, ensure_ascii=False) + "\n")

        print("\nSUMMARY")
        print(json.dumps(summary, indent=2))
        print(f"\nReport saved: {args.output}")

        if summary["unavailable_count"]:
            print(
                "Some queries were unavailable. They remain in the report "
                "and count as zero recall when answerable.",
                file=sys.stderr,
            )
            return 2

        return 0

    except SQLAlchemyError:
        print(
            "Evaluation failed: database operation failed.",
            file=sys.stderr,
        )
        return 1
    except (
        EmbeddingError,
        ValueError,
        KeyError,
        TypeError,
        OSError,
        subprocess.CalledProcessError,
    ) as exc:
        print(f"Evaluation failed: {exc}", file=sys.stderr)
        return 1
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
