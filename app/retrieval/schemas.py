"""Typed inputs, evidence citations, and retrieval outcomes."""

from datetime import datetime
from pathlib import PurePosixPath
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    computed_field,
    field_validator,
    model_validator,
)

Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
GitCommit = Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
NonblankString = Annotated[str, Field(strict=True, min_length=1, pattern=r"\S")]


class RetrievalQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    query: str = Field(strict=True, min_length=1, max_length=2000)
    top_k: int = Field(default=5, strict=True, ge=1, le=10)
    min_similarity: float = Field(
        default=0.5,
        strict=True,
        ge=-1.0,
        le=1.0,
        allow_inf_nan=False,
    )

    @field_validator("query", mode="before")
    @classmethod
    def normalize_query(cls, value):
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("query")
    @classmethod
    def require_searchable_text(cls, value: str) -> str:
        if not any(character.isalnum() for character in value):
            raise ValueError("Query must contain at least one letter or number.")
        return value


class Citation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    document_id: str = Field(pattern=r"^TF-[A-Z]+-[0-9]{3}$")
    title: NonblankString
    document_version: str = Field(
        pattern=r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$"
    )
    source_path: str
    source_commit: GitCommit
    document_sha256: Sha256
    section_path: tuple[NonblankString, ...]
    section_anchor: str = Field(pattern=r"^(?:document-root|heading-[0-9]{4,})$")
    chunk_id: Sha256
    chunk_sha256: Sha256
    body_char_start: int = Field(strict=True, ge=0)
    body_char_end: int = Field(strict=True, gt=0)
    ingestion_run_id: UUID
    ingested_at: AwareDatetime

    @field_validator("source_path")
    @classmethod
    def validate_source_path(cls, value: str) -> str:
        path = PurePosixPath(value)
        if (
            "\\" in value
            or path.is_absolute()
            or ".." in path.parts
            or str(path) != value
            or path.parts[:2] != ("data", "knowledge_base")
            or path.suffix != ".md"
            or path.name.lower() == "readme.md"
        ):
            raise ValueError("Expected a canonical knowledge-base Markdown path.")
        return value

    @field_validator("ingested_at")
    @classmethod
    def require_utc(cls, value: datetime) -> datetime:
        if value.utcoffset().total_seconds() != 0:
            raise ValueError("Ingestion timestamp must use UTC.")
        return value

    @model_validator(mode="after")
    def validate_offsets(self):
        if self.body_char_end <= self.body_char_start:
            raise ValueError("Chunk end must be greater than chunk start.")
        return self

    @computed_field
    @property
    def source_url(self) -> str:
        path = quote(self.source_path, safe="/")
        return f"https://github.com/parmisu/resolve-ai/blob/{self.source_commit}/{path}"


class RetrievalHit(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    text: NonblankString
    similarity: float = Field(ge=-1.0, le=1.0, allow_inf_nan=False)
    citation: Citation
    ranking_score: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class RetrievalSuccess(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["ok"] = "ok"
    query: str
    profile_id: Sha256
    hits: tuple[RetrievalHit, ...] = Field(min_length=1, max_length=10)


class RetrievalEmpty(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["empty"] = "empty"
    query: str
    profile_id: Sha256
    reason: Literal[
        "no_active_documents",
        "below_similarity_threshold",
        "no_usable_evidence",
    ]
    hits: tuple[RetrievalHit, ...] = Field(default=(), max_length=0)


class RetrievalUnavailable(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["unavailable"] = "unavailable"
    query: str
    reason: Literal[
        "embedding_unavailable",
        "database_unavailable",
        "index_not_ready",
        "invalid_index_metadata",
    ]
    hits: tuple[RetrievalHit, ...] = Field(default=(), max_length=0)


RetrievalResult = Annotated[
    RetrievalSuccess | RetrievalEmpty | RetrievalUnavailable,
    Field(discriminator="status"),
]
