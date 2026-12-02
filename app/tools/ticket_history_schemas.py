from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.models.enums import TicketStatus


class TicketHistoryContext(BaseModel):
    """Trusted application context, not model-controlled arguments."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    authenticated_user_id: UUID
    ticket_id: UUID


class TicketHistoryQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    limit: int = Field(default=5, strict=True, ge=1, le=20)


class TicketHistoryItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ticket_id: UUID
    status: TicketStatus
    message_excerpt: str = Field(strict=True, min_length=1, max_length=1000)
    message_truncated: bool = Field(strict=True)
    created_at: AwareDatetime
    updated_at: AwareDatetime
    version: int = Field(strict=True, ge=1)


class TicketHistorySuccess(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["ok"] = "ok"
    customer_id: UUID
    items: tuple[TicketHistoryItem, ...] = Field(max_length=20)
    has_more: bool = Field(strict=True)
    observed_at: AwareDatetime
    source: Literal["synthetic_ticket_database"] = "synthetic_ticket_database"


class TicketHistoryFailure(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["error"] = "error"
    code: Literal[
        "invalid_request",
        "environment_not_allowed",
        "access_denied",
        "database_timeout",
        "database_unavailable",
        "invalid_history_data",
    ]


TicketHistoryResult = Annotated[
    TicketHistorySuccess | TicketHistoryFailure,
    Field(discriminator="status"),
]
