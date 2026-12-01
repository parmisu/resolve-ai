"""Section-level retrieval metrics, independent of database and models."""

from collections.abc import Sequence
from typing import Literal

SectionKey = tuple[str, str, tuple[str, ...]]
RetrievalStatus = Literal["ok", "empty", "unavailable"]


def score_sections(
    expected: Sequence[SectionKey],
    retrieved: Sequence[SectionKey],
    *,
    status: RetrievalStatus,
    cutoffs: tuple[int, ...] = (1, 3, 5),
) -> dict:
    """Score ranked chunks against unique labeled section identities.

    Slice the ranked chunk list before deduplicating section identities.
    Negative controls have undefined recall and are reported separately.
    Unavailable retrieval receives zero recall for answerable queries.
    """
    if status not in {"ok", "empty", "unavailable"}:
        raise ValueError("Unknown retrieval status.")

    if not cutoffs or any(
        isinstance(k, bool) or not isinstance(k, int) or k < 1 for k in cutoffs
    ):
        raise ValueError("Cutoffs must contain positive integers.")

    if len(set(cutoffs)) != len(cutoffs):
        raise ValueError("Cutoffs must be unique.")

    if status != "ok" and retrieved:
        raise ValueError("Empty or unavailable outcomes cannot contain hits.")

    if status == "ok" and not retrieved:
        raise ValueError("Successful retrieval must contain at least one hit.")

    relevant = set(expected)
    if len(relevant) != len(expected):
        raise ValueError("Expected section labels must be unique.")

    metrics = {}

    for k in cutoffs:
        # Duplicate chunks still consume positions in the ranked result.
        returned = set(retrieved[:k])
        matched = relevant & returned

        metrics[str(k)] = {
            "matched_sections": len(matched),
            "recall": len(matched) / len(relevant) if relevant else None,
            "hit": bool(matched) if relevant else None,
            "complete": matched == relevant if relevant else None,
        }

    return {
        "status": status,
        "answerable": bool(relevant),
        "relevant_sections": len(relevant),
        "returned_hits": len(retrieved),
        "returned_any": bool(retrieved),
        "metrics": metrics,
    }


def summarize_scores(scores: Sequence[dict]) -> dict:
    """Aggregate answerable-query metrics without dropping failures."""
    if not scores:
        raise ValueError("Cannot summarize an empty evaluation.")

    cutoffs = tuple(scores[0]["metrics"])

    if any(tuple(score["metrics"]) != cutoffs for score in scores):
        raise ValueError("All scores must use the same cutoffs.")

    answerable = [score for score in scores if score["answerable"]]
    controls = [score for score in scores if not score["answerable"]]

    def unavailable_count(items):
        return sum(item["status"] == "unavailable" for item in items)

    aggregates = {}
    count = len(answerable)

    for k in cutoffs:
        aggregates[k] = {
            "macro_recall": (
                sum(score["metrics"][k]["recall"] for score in answerable) / count
                if count
                else None
            ),
            "hit_rate": (
                sum(score["metrics"][k]["hit"] for score in answerable) / count
                if count
                else None
            ),
            "complete_evidence_rate": (
                sum(score["metrics"][k]["complete"] for score in answerable) / count
                if count
                else None
            ),
        }

    unavailable = unavailable_count(scores)

    return {
        "queries": len(scores),
        "answerable_queries": count,
        "control_queries": len(controls),
        "unavailable_count": unavailable,
        "unavailable_rate": unavailable / len(scores),
        "answerable_unavailable_count": unavailable_count(answerable),
        "metrics": aggregates,
        "controls": {
            "returned_any_count": sum(score["returned_any"] for score in controls),
            "empty_count": sum(score["status"] == "empty" for score in controls),
            "unavailable_count": unavailable_count(controls),
        },
    }
