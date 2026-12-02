from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)

from app.models.enums import SubscriptionStatus


class SubscriptionLookupContext(BaseModel):
    """Server-owned context, never accepted directly from an LLM or client."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    authenticated_user_id: UUID
    ticket_id: UUID


class SubscriptionSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    subscription_id: UUID
    customer_id: UUID
    plan_code: str = Field(strict=True, min_length=1, max_length=50)
    status: SubscriptionStatus
    current_period_start: AwareDatetime
    current_period_end: AwareDatetime
    cancel_at_period_end: bool = Field(strict=True)
    record_updated_at: AwareDatetime
    observed_at: AwareDatetime
    source: Literal["synthetic_subscription_database"] = (
        "synthetic_subscription_database"
    )

    @model_validator(mode="after")
    def validate_snapshot(self):
        if not self.plan_code.strip():
            raise ValueError("Plan code must not be blank.")
        if self.current_period_end <= self.current_period_start:
            raise ValueError("Subscription period must have a positive duration.")
        return self


class SubscriptionLookupSuccess(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["ok"] = "ok"
    subscription: SubscriptionSnapshot


class SubscriptionLookupFailure(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["error"] = "error"
    code: Literal[
        "invalid_request",
        "environment_not_allowed",
        "access_denied",
        "subscription_not_found",
        "database_timeout",
        "database_unavailable",
        "invalid_subscription_data",
    ]


SubscriptionLookupResult = Annotated[
    SubscriptionLookupSuccess | SubscriptionLookupFailure,
    Field(discriminator="status"),
]
