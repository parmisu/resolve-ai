"""Structured draft text with application-owned source references."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.retrieval.schemas import Citation

SourceId = Annotated[
    str,
    Field(strict=True, pattern=r"^S[1-6]$"),
]


class DraftParagraph(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str = Field(
        strict=True,
        min_length=1,
        max_length=1200,
        pattern=r"\S",
    )
    source_ids: tuple[SourceId, ...] = Field(
        min_length=1,
        max_length=6,
    )

    @model_validator(mode="after")
    def reject_duplicate_references(self):
        if len(self.source_ids) != len(set(self.source_ids)):
            raise ValueError("Paragraph source IDs must be unique.")
        return self


class GeneratedDraft(BaseModel):
    """One concise draft paragraph before source and claim review."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    paragraphs: tuple[DraftParagraph, ...] = Field(
        min_length=1,
        max_length=1,
    )


class DraftSource(BaseModel):
    """Constructed from reviewed evidence by application code."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: SourceId
    quote: str = Field(
        strict=True,
        min_length=1,
        max_length=6000,
        pattern=r"\S",
    )
    citation: Citation


class DraftReady(BaseModel):
    """A draft for human review, never an authorization to send."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["draft_ready"] = "draft_ready"
    paragraphs: tuple[DraftParagraph, ...] = Field(
        min_length=1,
        max_length=4,
    )
    sources: tuple[DraftSource, ...] = Field(
        min_length=1,
        max_length=6,
    )
    requires_human_review: Literal[True] = True

    @model_validator(mode="after")
    def validate_reference_mapping(self):
        available = [source.source_id for source in self.sources]
        if len(available) != len(set(available)):
            raise ValueError("Source IDs must be unique.")

        chunk_ids = [source.citation.chunk_id for source in self.sources]
        if len(chunk_ids) != len(set(chunk_ids)):
            raise ValueError("A source chunk must appear only once.")

        used = {
            source_id
            for paragraph in self.paragraphs
            for source_id in paragraph.source_ids
        }

        if used != set(available):
            raise ValueError(
                "Every reference must resolve, and every source must be cited."
            )

        return self
