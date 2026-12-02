"""Validated advisory classification contracts."""

from enum import StrEnum
from typing import Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from app.models.enums import TicketCategory, TicketPriority


class ClassificationRoute(StrEnum):
    KNOWLEDGE = "knowledge"
    CLARIFY = "clarify"
    ACCOUNT_LOOKUP = "account_lookup"
    ESCALATE = "escalate"


class EscalationFlag(StrEnum):
    SECURITY_CONCERN = "security_concern"
    REFUND_ACTION = "refund_action"
    ACCOUNT_CHANGE = "account_change"
    SENSITIVE_DATA = "sensitive_data"
    HUMAN_REQUESTED = "human_requested"


class ClassificationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    message: str = Field(strict=True, min_length=1, max_length=2000)

    @field_validator("message", mode="before")
    @classmethod
    def strip_message(cls, value):
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("message")
    @classmethod
    def require_meaningful_text(cls, value: str) -> str:
        if not any(character.isalnum() for character in value):
            raise ValueError("Message must contain a letter or number.")
        return value


class ClassificationResult(BaseModel):
    """Model suggestion, not authorization or a ticket database update."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    category: TicketCategory
    priority: TicketPriority
    route_suggestion: ClassificationRoute

    # Required even when empty: the model must explicitly provide this field.
    escalation_flags: tuple[EscalationFlag, ...] = Field(max_length=5)

    rationale: str = Field(
        strict=True,
        min_length=1,
        max_length=300,
    )

    @field_validator("rationale", mode="before")
    @classmethod
    def strip_rationale(cls, value):
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("escalation_flags")
    @classmethod
    def unique_flags(
        cls,
        value: tuple[EscalationFlag, ...],
    ) -> tuple[EscalationFlag, ...]:
        if len(value) != len(set(value)):
            raise ValueError("Escalation flags must be unique.")
        return value

    @model_validator(mode="after")
    def validate_consistency(self) -> Self:
        escalating = self.route_suggestion == ClassificationRoute.ESCALATE

        if bool(self.escalation_flags) != escalating:
            raise ValueError(
                "Escalation requires flags, and flags require the escalate route."
            )

        if (
            self.category == TicketCategory.SECURITY
            and EscalationFlag.SECURITY_CONCERN not in self.escalation_flags
        ):
            raise ValueError(
                "Security classification requires the security_concern flag."
            )

        if (
            EscalationFlag.SECURITY_CONCERN in self.escalation_flags
            and self.priority not in {TicketPriority.HIGH, TicketPriority.URGENT}
        ):
            raise ValueError("Security concerns require high or urgent priority.")

        return self
