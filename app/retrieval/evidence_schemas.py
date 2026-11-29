"""Structured evidence decisions before drafting a support response."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.retrieval.schemas import Sha256

EvidenceVerdict = Literal[
    "supported",
    "clarification_required",
    "unsupported",
    "conflicting_evidence",
    "account_lookup_required",
    "human_review_required",
]


class EvidenceQuote(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    chunk_id: Sha256
    quote: str = Field(
        strict=True,
        min_length=1,
        max_length=6000,
        pattern=r"\S",
    )


class EvidenceAssessment(BaseModel):
    """Model output; quoted evidence still requires application validation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    verdict: EvidenceVerdict

    # Required in model output, even when the correct value is [].
    evidence: tuple[EvidenceQuote, ...] = Field(max_length=6)

    @model_validator(mode="after")
    def validate_evidence_requirements(self):
        identities = [(item.chunk_id, item.quote) for item in self.evidence]
        if len(identities) != len(set(identities)):
            raise ValueError("Duplicate evidence quotes are not allowed.")

        if self.verdict == "supported":
            if not self.evidence:
                raise ValueError("Supported decisions require quoted evidence.")

        elif self.verdict == "conflicting_evidence":
            if len(self.evidence) < 2:
                raise ValueError("Conflicting evidence requires at least two quotes.")

        elif self.evidence:
            raise ValueError("This verdict must return an empty evidence list.")

        return self


class EvidenceSpan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    chunk_id: Sha256
    start_line: int = Field(strict=True, ge=1)
    end_line: int = Field(strict=True, ge=1)

    @model_validator(mode="after")
    def validate_line_order(self):
        if self.end_line < self.start_line:
            raise ValueError("End line must not precede start line.")
        return self


class EvidenceSelection(BaseModel):
    """Model selects source lines; application code extracts their text."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    verdict: EvidenceVerdict
    spans: tuple[EvidenceSpan, ...] = Field(max_length=6)

    @model_validator(mode="after")
    def validate_selection(self):
        identities = [
            (span.chunk_id, span.start_line, span.end_line) for span in self.spans
        ]
        if len(identities) != len(set(identities)):
            raise ValueError("Duplicate spans are not allowed.")

        if self.verdict == "supported":
            if not self.spans:
                raise ValueError("Supported decisions require source spans.")
        elif self.verdict == "conflicting_evidence":
            if len(self.spans) < 2:
                raise ValueError("Conflicts require at least two source spans.")
        elif self.spans:
            raise ValueError("This verdict requires an empty spans list.")

        return self
