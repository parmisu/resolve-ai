import pytest
from pydantic import ValidationError

from app.retrieval.chunking import sha256_text
from app.retrieval.draft_schemas import (
    DraftParagraph,
    DraftReady,
    DraftSource,
    GeneratedDraft,
)
from app.retrieval.schemas import Citation

TEXT = "The Team plan costs $39 USD monthly per workspace, excluding taxes."


def make_source(source_id="S1", chunk_id="c" * 64):
    return DraftSource(
        source_id=source_id,
        quote=TEXT,
        citation=Citation(
            document_id="TF-SUB-001",
            title="TaskFlow Subscription Plans",
            document_version="1.0.0",
            source_path="data/knowledge_base/subscription-plans.md",
            source_commit="a" * 40,
            document_sha256="b" * 64,
            section_path=("TaskFlow Subscription Plans", "Available plans"),
            section_anchor="heading-0002",
            chunk_id=chunk_id,
            chunk_sha256=sha256_text(TEXT),
            body_char_start=0,
            body_char_end=len(TEXT),
            ingestion_run_id="00000000-0000-0000-0000-000000000001",
            ingested_at="2026-11-29T00:00:00Z",
        ),
    )


def make_paragraph(source_ids=("S1",)):
    return DraftParagraph(text=TEXT, source_ids=source_ids)


def test_valid_draft_preserves_source_and_requires_review():
    source = make_source()
    draft = DraftReady(
        paragraphs=(make_paragraph(),),
        sources=(source,),
    )

    assert draft.requires_human_review is True
    assert draft.sources[0].quote == TEXT
    assert draft.sources[0].citation == source.citation
    assert "/blob/" + "a" * 40 + "/" in source.citation.source_url


@pytest.mark.parametrize("text", ["", " \n\t", "x" * 1201])
def test_invalid_paragraph_text_is_rejected(text):
    with pytest.raises(ValidationError):
        DraftParagraph(text=text, source_ids=("S1",))


def test_paragraph_requires_at_least_one_reference():
    with pytest.raises(ValidationError):
        DraftParagraph(text=TEXT, source_ids=())


def test_duplicate_paragraph_references_are_rejected():
    with pytest.raises(ValidationError):
        make_paragraph(("S1", "S1"))


@pytest.mark.parametrize("source_id", ["S0", "S7", "invented", "https://example.com"])
def test_invalid_reference_ids_are_rejected(source_id):
    with pytest.raises(ValidationError):
        make_paragraph((source_id,))


def test_reference_must_resolve_to_supplied_source():
    with pytest.raises(ValidationError):
        DraftReady(
            paragraphs=(make_paragraph(("S2",)),),
            sources=(make_source(),),
        )


def test_unused_sources_are_rejected():
    with pytest.raises(ValidationError):
        DraftReady(
            paragraphs=(make_paragraph(),),
            sources=(
                make_source(),
                make_source("S2", "d" * 64),
            ),
        )


def test_duplicate_source_ids_are_rejected():
    with pytest.raises(ValidationError):
        DraftReady(
            paragraphs=(make_paragraph(),),
            sources=(
                make_source(),
                make_source("S1", "d" * 64),
            ),
        )


def test_duplicate_source_chunks_are_rejected():
    with pytest.raises(ValidationError):
        DraftReady(
            paragraphs=(make_paragraph(("S1", "S2")),),
            sources=(
                make_source("S1"),
                make_source("S2"),
            ),
        )


def test_model_cannot_supply_its_own_source_mapping():
    with pytest.raises(ValidationError):
        GeneratedDraft.model_validate(
            {
                "paragraphs": [{"text": TEXT, "source_ids": ["S1"]}],
                "sources": [{"url": "https://invented.example"}],
            }
        )


def test_empty_generated_draft_is_rejected():
    with pytest.raises(ValidationError):
        GeneratedDraft(paragraphs=())


def test_review_cannot_be_disabled():
    with pytest.raises(ValidationError):
        DraftReady(
            paragraphs=(make_paragraph(),),
            sources=(make_source(),),
            requires_human_review=False,
        )


def test_generated_draft_rejects_multiple_paragraphs():
    with pytest.raises(ValidationError):
        GeneratedDraft(
            paragraphs=(
                make_paragraph(),
                make_paragraph(),
            )
        )
