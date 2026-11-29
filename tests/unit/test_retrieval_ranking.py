import hashlib

import pytest

from app.retrieval.ranking import has_evidence_body, rank_hits
from app.retrieval.schemas import Citation, RetrievalHit


def make_hit(
    number: int,
    text: str,
    similarity: float,
    *,
    title: str = "Knowledge document",
) -> RetrievalHit:
    citation = Citation(
        document_id="TF-TST-001",
        title=title,
        document_version="1.0.0",
        source_path="data/knowledge_base/test.md",
        source_commit="a" * 40,
        document_sha256="b" * 64,
        section_path=(title,),
        section_anchor="heading-0001",
        chunk_id=f"{number:064x}",
        chunk_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        body_char_start=0,
        body_char_end=len(text),
        ingestion_run_id="00000000-0000-0000-0000-000000000001",
        ingested_at="2026-11-29T00:00:00Z",
    )
    return RetrievalHit(
        text=text,
        similarity=similarity,
        citation=citation,
    )


@pytest.mark.parametrize(
    "text",
    [
        "",
        " \n\t",
        "# Subscription Plans\n\n",
        "# Subscription Plans\n\n## Available plans\n",
    ],
)
def test_heading_only_content_is_not_evidence(text):
    assert has_evidence_body(text) is False


def test_table_content_is_usable_evidence():
    text = "## Available plans\n\n| Plan | Price |\n|---|---|\n| Team | $39 |\n"
    assert has_evidence_body(text) is True


def test_exact_plan_evidence_can_outrank_generic_semantic_matches():
    policy = make_hit(
        1,
        "# Support policy\n\nTaskFlow is a fictional service.",
        0.69,
        title="TaskFlow Support Policy",
    )
    roles = make_hit(
        2,
        "## Workspace roles\n\nOwners invite users and manage projects.",
        0.67,
        title="TaskFlow Product Guide",
    )
    plans = make_hit(
        3,
        "## Available plans\n\n"
        "The Team plan includes 15 members and 50 active projects.",
        0.63,
        title="TaskFlow Subscription Plans",
    )
    heading = make_hit(
        4,
        "# TaskFlow Subscription Plans\n\n",
        0.95,
        title="TaskFlow Subscription Plans",
    )

    ranked = rank_hits(
        "What is included in the TaskFlow Team plan?",
        [policy, roles, plans, heading],
    )

    assert ranked[0].citation.chunk_id == plans.citation.chunk_id
    assert heading.citation.chunk_id not in {hit.citation.chunk_id for hit in ranked}
    assert ranked[0].similarity == plans.similarity


def test_ranking_preserves_evidence_and_does_not_mutate_input():
    original = make_hit(
        1,
        "## Refunds\n\nRefund requests require human review.",
        0.75,
    )
    original_data = original.model_dump()

    ranked = rank_hits("How do refunds work?", [original])

    assert original.model_dump() == original_data
    assert original.ranking_score is None
    assert ranked[0].ranking_score is not None
    assert ranked[0].text == original.text
    assert ranked[0].citation == original.citation
    assert ranked[0].similarity == original.similarity


def test_no_lexical_overlap_preserves_semantic_order():
    lower = make_hit(1, "Owners manage workspace settings.", 0.60)
    higher = make_hit(2, "Members create projects.", 0.80)

    ranked = rank_hits("Astronomy galaxies", [lower, higher])

    assert [hit.citation.chunk_id for hit in ranked] == [
        higher.citation.chunk_id,
        lower.citation.chunk_id,
    ]


def test_ties_are_deterministic_regardless_of_input_order():
    first = make_hit(1, "The Team plan supports shared projects.", 0.70)
    second = make_hit(2, "The Team plan supports shared projects.", 0.70)

    forward = rank_hits("Team plan", [first, second])
    reverse = rank_hits("Team plan", [second, first])

    expected = [first.citation.chunk_id, second.citation.chunk_id]
    assert [hit.citation.chunk_id for hit in forward] == expected
    assert [hit.citation.chunk_id for hit in reverse] == expected


def test_empty_candidates_return_empty_results():
    assert rank_hits("Team plan", []) == []


def test_heading_only_candidates_return_empty_results():
    heading = make_hit(1, "# Team plan\n\n", 0.99)

    assert rank_hits("Team plan", [heading]) == []


def test_universal_terms_do_not_add_lexical_ranking_credit():
    first = make_hit(
        1,
        "TaskFlow supports workspace settings.",
        0.80,
    )
    second = make_hit(
        2,
        "TaskFlow supports project management.",
        0.60,
    )

    ranked = rank_hits("TaskFlow", [second, first])

    assert [hit.citation.chunk_id for hit in ranked] == [
        first.citation.chunk_id,
        second.citation.chunk_id,
    ]
    assert ranked[0].ranking_score == pytest.approx(1.0 / 61)
    assert ranked[1].ranking_score == pytest.approx(1.0 / 62)
