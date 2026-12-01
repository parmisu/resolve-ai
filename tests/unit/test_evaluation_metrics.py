import pytest

from app.retrieval.evaluation_metrics import score_sections, summarize_scores

PLANS = (
    "TF-SUB-001",
    "1.0.0",
    ("TaskFlow Subscription Plans", "Available plans"),
)
INVITATIONS = (
    "TF-PRD-001",
    "1.0.0",
    ("TaskFlow Product Guide", "Invite teammates"),
)
UNRELATED = (
    "TF-TRB-001",
    "1.0.0",
    ("TaskFlow Troubleshooting", "Password reset"),
)


def test_partial_evidence_is_not_complete():
    score = score_sections(
        [PLANS, INVITATIONS],
        [PLANS, UNRELATED],
        status="ok",
    )

    assert score["metrics"]["3"] == {
        "matched_sections": 1,
        "recall": 0.5,
        "hit": True,
        "complete": False,
    }


def test_duplicate_chunks_consume_rank_positions_without_extra_credit():
    score = score_sections(
        [PLANS, INVITATIONS],
        [PLANS, PLANS, PLANS, INVITATIONS],
        status="ok",
    )

    assert score["metrics"]["1"]["recall"] == 0.5
    assert score["metrics"]["3"]["recall"] == 0.5
    assert score["metrics"]["3"]["complete"] is False
    assert score["metrics"]["5"]["recall"] == 1.0
    assert score["metrics"]["5"]["complete"] is True


def test_wrong_document_version_does_not_match():
    old_plans = (PLANS[0], "0.9.0", PLANS[2])
    score = score_sections([PLANS], [old_plans], status="ok")

    assert score["metrics"]["5"]["recall"] == 0.0
    assert score["metrics"]["5"]["hit"] is False


@pytest.mark.parametrize("status", ["empty", "unavailable"])
def test_no_evidence_scores_zero_for_answerable_queries(status):
    score = score_sections([PLANS], [], status=status)

    assert score["metrics"]["5"]["recall"] == 0.0
    assert score["metrics"]["5"]["complete"] is False


@pytest.mark.parametrize(
    ("status", "retrieved"),
    [
        ("ok", [UNRELATED]),
        ("empty", []),
        ("unavailable", []),
    ],
)
def test_controls_have_undefined_recall(status, retrieved):
    score = score_sections([], retrieved, status=status)

    assert score["answerable"] is False
    assert score["metrics"]["5"]["recall"] is None
    assert score["metrics"]["5"]["hit"] is None
    assert score["metrics"]["5"]["complete"] is None


def test_macro_average_includes_failures_and_excludes_controls():
    scores = [
        score_sections([PLANS], [PLANS], status="ok"),
        score_sections(
            [PLANS, INVITATIONS],
            [PLANS],
            status="ok",
        ),
        score_sections([PLANS], [], status="unavailable"),
        score_sections([], [UNRELATED], status="ok"),
        score_sections([], [], status="empty"),
        score_sections([], [], status="unavailable"),
    ]

    summary = summarize_scores(scores)
    metrics = summary["metrics"]["5"]

    assert summary["queries"] == 6
    assert summary["answerable_queries"] == 3
    assert summary["control_queries"] == 3
    assert metrics["macro_recall"] == pytest.approx(0.5)
    assert metrics["hit_rate"] == pytest.approx(2 / 3)
    assert metrics["complete_evidence_rate"] == pytest.approx(1 / 3)
    assert summary["unavailable_count"] == 2
    assert summary["unavailable_rate"] == pytest.approx(2 / 6)
    assert summary["answerable_unavailable_count"] == 1
    assert summary["controls"] == {
        "returned_any_count": 1,
        "empty_count": 1,
        "unavailable_count": 1,
    }


def test_controls_only_do_not_produce_fake_perfect_recall():
    summary = summarize_scores([score_sections([], [], status="empty")])

    assert summary["metrics"]["5"]["macro_recall"] is None
    assert summary["metrics"]["5"]["complete_evidence_rate"] is None


@pytest.mark.parametrize(
    ("status", "retrieved"),
    [
        ("empty", [PLANS]),
        ("unavailable", [PLANS]),
        ("ok", []),
        ("unknown", []),
    ],
)
def test_inconsistent_outcomes_are_rejected(status, retrieved):
    with pytest.raises(ValueError):
        score_sections([PLANS], retrieved, status=status)


def test_duplicate_gold_labels_are_rejected():
    with pytest.raises(ValueError, match="unique"):
        score_sections([PLANS, PLANS], [PLANS], status="ok")


@pytest.mark.parametrize(
    "cutoffs",
    [(), (0,), (-1,), (True,), (1.5,), (1, 1)],
)
def test_invalid_cutoffs_are_rejected(cutoffs):
    with pytest.raises(ValueError):
        score_sections(
            [PLANS],
            [PLANS],
            status="ok",
            cutoffs=cutoffs,
        )


def test_empty_evaluation_is_rejected():
    with pytest.raises(ValueError, match="empty"):
        summarize_scores([])


def test_mixed_cutoffs_are_rejected():
    scores = [
        score_sections([PLANS], [PLANS], status="ok", cutoffs=(1,)),
        score_sections([PLANS], [PLANS], status="ok", cutoffs=(3,)),
    ]

    with pytest.raises(ValueError, match="same cutoffs"):
        summarize_scores(scores)
