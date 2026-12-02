"""Application-owned routing policy for advisory classifications."""

from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.agents.classification_schemas import (
    ClassificationRequest,
    ClassificationResult,
    ClassificationRoute,
    EscalationFlag,
)
from app.agents.request_guards import explicit_request_flags
from app.retrieval.request_scope import requires_account_lookup


class ClassificationContext(BaseModel):
    """Construct from trusted application data, never from model output."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    existing_mandatory_escalation: bool = Field(strict=True)
    required_flags: tuple[EscalationFlag, ...] = Field(max_length=5)

    @model_validator(mode="after")
    def unique_flags(self) -> Self:
        if len(self.required_flags) != len(set(self.required_flags)):
            raise ValueError("Required flags must be unique.")
        return self


class ClassificationDecision(BaseModel):
    """Validated model suggestion plus the application's effective route."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    classification: ClassificationResult
    route: ClassificationRoute
    mandatory_escalation: bool = Field(strict=True)
    preserved_existing_escalation: bool = Field(strict=True)
    escalation_flags: tuple[EscalationFlag, ...]
    account_lookup_required: bool = Field(strict=True)

    @model_validator(mode="after")
    def validate_decision(self) -> Self:
        if len(self.escalation_flags) != len(set(self.escalation_flags)):
            raise ValueError("Escalation flags must be unique.")

        if not set(self.classification.escalation_flags).issubset(
            self.escalation_flags
        ):
            raise ValueError("Model escalation flags cannot be discarded.")

        required = self.preserved_existing_escalation or bool(self.escalation_flags)
        if self.mandatory_escalation != required:
            raise ValueError("Mandatory escalation is inconsistent.")

        if required:
            expected_route = ClassificationRoute.ESCALATE
        elif self.account_lookup_required:
            expected_route = ClassificationRoute.ACCOUNT_LOOKUP
        else:
            expected_route = self.classification.route_suggestion

        if self.route != expected_route:
            raise ValueError("Effective route is inconsistent with policy.")

        return self


def apply_classification_policy(
    request: ClassificationRequest,
    classification: ClassificationResult,
    context: ClassificationContext,
) -> ClassificationDecision:
    """Preserve mandatory escalation and apply existing account routing."""
    request = ClassificationRequest.model_validate(request)
    classification = ClassificationResult.model_validate(classification)
    context = ClassificationContext.model_validate(context)

    flags = tuple(
        sorted(
            set(classification.escalation_flags)
            | set(context.required_flags)
            | set(explicit_request_flags(request.message)),
            key=lambda flag: flag.value,
        )
    )

    mandatory = context.existing_mandatory_escalation or bool(flags)
    account_lookup = (
        requires_account_lookup(request.message)
        or classification.route_suggestion == ClassificationRoute.ACCOUNT_LOOKUP
    )

    if mandatory:
        route = ClassificationRoute.ESCALATE
    elif account_lookup:
        route = ClassificationRoute.ACCOUNT_LOOKUP
    else:
        route = classification.route_suggestion

    return ClassificationDecision(
        classification=classification,
        route=route,
        mandatory_escalation=mandatory,
        preserved_existing_escalation=context.existing_mandatory_escalation,
        escalation_flags=flags,
        account_lookup_required=account_lookup,
    )
