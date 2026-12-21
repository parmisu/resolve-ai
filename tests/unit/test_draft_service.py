import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from app.agents.classification_policy import ClassificationContext
from app.agents.classification_schemas import (
    ClassificationRequest,
    ClassificationResult,
)
from app.agents.tool_recovery import ResilientPolicyToolRouter
from app.agents.tool_routing import ToolName, ToolRoutingContext
from app.retrieval.chunking import sha256_text
from app.retrieval.draft_review import (
    DraftReview,
    DraftReviewError,
    ParagraphReview,
)
from app.retrieval.draft_schemas import (
    DraftParagraph,
    DraftSource,
    GeneratedDraft,
)
from app.retrieval.draft_service import prepare_draft, render_draft
from app.retrieval.drafting import DraftCandidate, DraftGenerationError
from app.retrieval.evidence import EVIDENCE_MODEL, OllamaEvidenceAssessor
from app.retrieval.evidence_schemas import EvidenceAssessment, EvidenceQuote
from app.retrieval.schemas import (
    Citation,
    RetrievalEmpty,
    RetrievalHit,
    RetrievalSuccess,
    RetrievalUnavailable,
)

TEXT = (
    "The Team plan costs $39 USD per workspace per month, excluding applicable taxes."
)
QUESTION = "How much does the Team plan cost?"


@pytest.fixture
def pipeline():
    citation = Citation(
        document_id="TF-SUB-001",
        title="TaskFlow Subscription Plans",
        document_version="1.0.0",
        source_path="data/knowledge_base/subscription-plans.md",
        source_commit="a" * 40,
        document_sha256="b" * 64,
        section_path=("TaskFlow Subscription Plans", "Available plans"),
        section_anchor="heading-0002",
        chunk_id="c" * 64,
        chunk_sha256=sha256_text(TEXT),
        body_char_start=0,
        body_char_end=len(TEXT),
        ingestion_run_id="00000000-0000-0000-0000-000000000001",
        ingested_at="2026-11-29T00:00:00Z",
    )
    retrieval = RetrievalSuccess(
        query=QUESTION,
        profile_id="d" * 64,
        hits=(RetrievalHit(text=TEXT, similarity=0.8, citation=citation),),
    )

    assessor = Mock()
    assessor.assess.return_value = EvidenceAssessment(
        verdict="supported",
        evidence=(EvidenceQuote(chunk_id=citation.chunk_id, quote=TEXT),),
    )

    candidate = DraftCandidate(
        query=QUESTION,
        generated=GeneratedDraft(
            paragraphs=(DraftParagraph(text=TEXT, source_ids=("S1",)),)
        ),
        sources=(DraftSource(source_id="S1", quote=TEXT, citation=citation),),
    )
    generator = Mock()
    generator.generate.return_value = candidate

    reviewer = Mock()
    reviewer.review.return_value = DraftReview(
        addresses_question=True,
        paragraphs=(ParagraphReview(paragraph_number=1, verdict="supported"),),
    )

    return SimpleNamespace(
        retrieval=retrieval,
        assessor=assessor,
        generator=generator,
        reviewer=reviewer,
        candidate=candidate,
    )


def run_pipeline(pipeline):
    return prepare_draft(
        pipeline.retrieval,
        assessor=pipeline.assessor,
        generator=pipeline.generator,
        reviewer=pipeline.reviewer,
    )


def test_success_preserves_references_and_requires_human_review(pipeline):
    result = run_pipeline(pipeline)

    assert result.status == "draft_ready"
    assert result.requires_human_review is True
    assert result.paragraphs[0].text == TEXT
    assert result.sources == pipeline.candidate.sources

    request, outcome = pipeline.generator.generate.call_args.args
    assert request.query == QUESTION
    assert outcome.status == "evidence_ready"
    pipeline.reviewer.review.assert_called_once_with(pipeline.candidate)


def test_renderer_includes_review_notice_and_immutable_source(pipeline):
    result = run_pipeline(pipeline)
    rendered = render_draft(result)

    assert rendered.startswith("DRAFT — HUMAN APPROVAL REQUIRED")
    assert f"{TEXT} [S1]" in rendered
    assert "TF-SUB-001, v1.0.0" in rendered
    assert result.sources[0].citation.source_url in rendered


@pytest.mark.parametrize("status", ["empty", "unavailable"])
def test_retrieval_failure_or_empty_result_skips_generation(pipeline, status):
    if status == "empty":
        pipeline.retrieval = RetrievalEmpty(
            query=QUESTION,
            profile_id="d" * 64,
            reason="below_similarity_threshold",
        )
    else:
        pipeline.retrieval = RetrievalUnavailable(
            query=QUESTION,
            reason="database_unavailable",
        )

    result = run_pipeline(pipeline)

    assert result.status != "draft_ready"
    pipeline.assessor.assess.assert_not_called()
    pipeline.generator.generate.assert_not_called()
    pipeline.reviewer.review.assert_not_called()


def test_unsupported_assessment_skips_generation(pipeline):
    pipeline.assessor.assess.return_value = EvidenceAssessment(
        verdict="unsupported",
        evidence=(),
    )

    result = run_pipeline(pipeline)

    assert result.status == "abstained"
    assert result.reason == "unsupported"
    pipeline.generator.generate.assert_not_called()
    pipeline.reviewer.review.assert_not_called()


def test_personal_account_question_skips_generation(pipeline):
    pipeline.retrieval = pipeline.retrieval.model_copy(
        update={"query": "Why was my credit card charged $78 yesterday?"}
    )

    result = run_pipeline(pipeline)

    assert result.reason == "account_lookup_required"
    pipeline.assessor.assess.assert_not_called()
    pipeline.generator.generate.assert_not_called()
    pipeline.reviewer.review.assert_not_called()


def test_generation_failure_does_not_expose_candidate(pipeline):
    pipeline.generator.generate.side_effect = DraftGenerationError(
        "Internal model failure"
    )

    result = run_pipeline(pipeline)

    assert result.reason == "generation_failed"
    assert "Internal model failure" not in result.model_dump_json()
    pipeline.reviewer.review.assert_not_called()


@pytest.mark.parametrize("change", ["question", "source", "reference"])
def test_changed_question_sources_or_references_are_rejected(pipeline, change):
    candidate = pipeline.candidate

    if change == "question":
        candidate = replace(candidate, query="A different question?")
    elif change == "source":
        changed_source = candidate.sources[0].model_copy(
            update={"quote": "The plan is free."}
        )
        candidate = replace(candidate, sources=(changed_source,))
    else:
        candidate = replace(
            candidate,
            generated=GeneratedDraft(
                paragraphs=(DraftParagraph(text=TEXT, source_ids=("S2",)),)
            ),
        )

    pipeline.generator.generate.return_value = candidate

    result = run_pipeline(pipeline)

    assert result.reason == "candidate_mismatch"
    pipeline.reviewer.review.assert_not_called()


@pytest.mark.parametrize("failure", ["rejected", "incomplete", "timeout"])
def test_failed_review_never_returns_draft_text(pipeline, failure):
    if failure == "rejected":
        pipeline.reviewer.review.return_value = DraftReview(
            addresses_question=True,
            paragraphs=(
                ParagraphReview(
                    paragraph_number=1,
                    verdict="unsupported_claim",
                ),
            ),
        )
    elif failure == "incomplete":
        pipeline.reviewer.review.return_value = DraftReview(
            addresses_question=True,
            paragraphs=(ParagraphReview(paragraph_number=2, verdict="supported"),),
        )
    else:
        pipeline.reviewer.review.side_effect = DraftReviewError(
            "Internal timeout details"
        )

    result = run_pipeline(pipeline)

    assert result.status == "draft_unavailable"
    assert result.reason == (
        "review_rejected" if failure == "rejected" else "review_failed"
    )
    payload = result.model_dump()
    assert "paragraphs" not in payload
    assert "sources" not in payload
    assert TEXT not in result.model_dump_json()
    assert "Internal timeout details" not in result.model_dump_json()


def test_supported_but_incomplete_answer_is_withheld(pipeline):
    pipeline.reviewer.review.return_value = DraftReview(
        addresses_question=False,
        paragraphs=(ParagraphReview(paragraph_number=1, verdict="supported"),),
    )

    result = run_pipeline(pipeline)

    assert result.reason == "review_rejected"
    assert result.requires_human_review is True


@pytest.mark.parametrize("has_evidence", [True, False], ids=["supported", "empty"])
def test_routed_retrieval_feeds_the_draft_guardrails(pipeline, has_evidence):
    retrieval = pipeline.retrieval
    if not has_evidence:
        retrieval = RetrievalEmpty(
            query=QUESTION,
            profile_id="d" * 64,
            reason="below_similarity_threshold",
        )
    retriever = Mock()
    retriever.retrieve.return_value = retrieval
    subscription = Mock()
    history = Mock()
    router = ResilientPolicyToolRouter(
        retriever=retriever,
        subscription=subscription,
        history=history,
        audit_sink=Mock(),
    )
    routed = router.execute(
        ClassificationRequest(message=QUESTION),
        ClassificationResult(
            category="billing_and_subscription",
            priority="normal",
            route_suggestion="knowledge",
            escalation_flags=(),
            rationale="Published plan pricing.",
        ),
        ToolRoutingContext(
            authenticated_user_id=uuid4(),
            ticket_id=uuid4(),
            expected_customer_id=uuid4(),
            policy=ClassificationContext(
                existing_mandatory_escalation=False, required_flags=()
            ),
        ),
    )

    assert routed.outcome.status == "tools_completed"
    assert routed.outcome.attempted_tools == (ToolName.RETRIEVAL,)
    assert routed.attempts_used == 1
    assert routed.outcome.retrieval == retrieval
    subscription.lookup.assert_not_called()
    history.lookup.assert_not_called()

    pipeline.retrieval = routed.outcome.retrieval
    draft = run_pipeline(pipeline)
    assert draft.requires_human_review is True
    if has_evidence:
        assert draft.status == "draft_ready"
        assert draft.sources == pipeline.candidate.sources
        assert draft.paragraphs[0].text == TEXT
    else:
        assert draft.status == "abstained"
        assert draft.reason == "unsupported"
        assert draft.evidence == ()
        pipeline.assessor.assess.assert_not_called()
        pipeline.generator.generate.assert_not_called()
        pipeline.reviewer.review.assert_not_called()


def test_conflicting_source_prices_abstain_before_draft_generation(pipeline):
    first = pipeline.retrieval.hits[0]
    conflicting_text = TEXT.replace("$39", "$49")
    second = RetrievalHit(
        text=conflicting_text,
        similarity=0.95,
        citation=first.citation.model_copy(
            update={
                "document_id": "TF-BILL-002",
                "source_path": "data/knowledge_base/billing-and-refunds.md",
                "chunk_id": "e" * 64,
                "chunk_sha256": sha256_text(conflicting_text),
                "body_char_end": len(conflicting_text),
            }
        ),
    )
    pipeline.retrieval = pipeline.retrieval.model_copy(update={"hits": (second, first)})

    def respond_to_assessment(request):
        payload = json.loads(request.content)
        evidence = json.loads(payload["messages"][1]["content"])["evidence"]
        assert [source["lines"][0]["text"] for source in evidence] == [
            conflicting_text,
            TEXT,
        ]
        return httpx.Response(
            200,
            json={
                "model": EVIDENCE_MODEL,
                "done": True,
                "done_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "verdict": "conflicting_evidence",
                            "spans": [
                                {
                                    "chunk_id": source["chunk_id"],
                                    "start_line": 1,
                                    "end_line": 1,
                                }
                                for source in evidence
                            ],
                        }
                    ),
                },
            },
        )

    handler = Mock(side_effect=respond_to_assessment)
    with httpx.Client(
        base_url="http://ollama.test",
        transport=httpx.MockTransport(handler),
    ) as client:
        pipeline.assessor = OllamaEvidenceAssessor(client)
        outcome = run_pipeline(pipeline)

    assert outcome.status == "abstained"
    assert outcome.reason == "conflicting_evidence"
    assert outcome.requires_human_review is True
    assert outcome.evidence == ()
    assert "$39" not in outcome.message and "$49" not in outcome.message
    handler.assert_called_once()
    pipeline.generator.generate.assert_not_called()
    pipeline.reviewer.review.assert_not_called()
