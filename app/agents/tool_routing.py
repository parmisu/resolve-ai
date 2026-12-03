"""Bounded, application-controlled execution of read-only tools."""

from enum import StrEnum
from typing import Literal, Protocol
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    model_validator,
)

from app.agents.classification_policy import (
    ClassificationContext,
    apply_classification_policy,
)
from app.agents.classification_schemas import (
    ClassificationRequest,
    ClassificationResult,
    ClassificationRoute,
)
from app.retrieval.schemas import RetrievalQuery, RetrievalResult
from app.tools.subscription_schemas import (
    SubscriptionLookupContext,
    SubscriptionLookupResult,
)
from app.tools.ticket_history_schemas import (
    TicketHistoryContext,
    TicketHistoryQuery,
    TicketHistoryResult,
)


class ToolName(StrEnum):
    RETRIEVAL = "retrieval"
    SUBSCRIPTION = "subscription"
    HISTORY = "history"


class ToolRoutingContext(BaseModel):
    """Construct from authenticated application state, not model output.

    expected_customer_id must come from the authorized current ticket.
    This model validates structure; it does not authenticate the caller.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    authenticated_user_id: UUID
    ticket_id: UUID
    expected_customer_id: UUID
    policy: ClassificationContext
    include_history: bool = Field(default=False, strict=True)


class ToolRoutingOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal[
        "tools_completed",
        "handoff_required",
        "clarification_required",
        "failed",
    ]
    reason: Literal[
        "tools_completed",
        "mandatory_escalation",
        "clarification_required",
        "invalid_request",
        "budget_exceeded",
        "tool_exception",
        "invalid_tool_result",
        "tool_failed",
    ]
    route: ClassificationRoute | None = None
    attempted_tools: tuple[ToolName, ...] = Field(default=(), max_length=2)

    retrieval: RetrievalResult | None = None
    subscription: SubscriptionLookupResult | None = None
    history: TicketHistoryResult | None = None

    requires_human_review: Literal[True] = True

    @model_validator(mode="after")
    def validate_outcome(self):
        expected_status = {
            "tools_completed": "tools_completed",
            "mandatory_escalation": "handoff_required",
            "clarification_required": "clarification_required",
        }.get(self.reason, "failed")

        if self.status != expected_status:
            raise ValueError("Status and reason do not match.")

        if len(set(self.attempted_tools)) != len(self.attempted_tools):
            raise ValueError("A tool cannot be attempted twice.")

        if self.status != "tools_completed":
            if any(
                item is not None
                for item in (self.retrieval, self.subscription, self.history)
            ):
                raise ValueError("Incomplete runs cannot expose partial results.")

        return self


class Retriever(Protocol):
    def retrieve(self, query: RetrievalQuery) -> RetrievalResult: ...


class SubscriptionReader(Protocol):
    def lookup(
        self, context: SubscriptionLookupContext
    ) -> SubscriptionLookupResult: ...


class HistoryReader(Protocol):
    def lookup(
        self,
        context: TicketHistoryContext,
        query: TicketHistoryQuery,
    ) -> TicketHistoryResult: ...


class InvalidToolResult(ValueError):
    pass


def plain_data(value):
    """Revalidate model contents instead of trusting model instances."""
    if isinstance(value, BaseModel):
        return value.model_dump(mode="python", round_trip=True)
    return value


class PolicyToolRouter:
    """Execute a fixed allowlist with no model-directed tool names.

    Limits apply per execute() call. Workflow-wide budgets, authentication,
    stale-ticket checks, persistence, and wall-clock deadlines belong to
    the application/workflow integration.
    """

    def __init__(
        self,
        *,
        retriever: Retriever,
        subscription: SubscriptionReader,
        history: HistoryReader,
        max_calls: int = 2,
    ):
        if type(max_calls) is not int or not 0 <= max_calls <= 2:
            raise ValueError("max_calls must be an integer from 0 to 2.")

        self._retriever = retriever
        self._subscription = subscription
        self._history = history
        self._max_calls = max_calls

    def execute(
        self,
        request: ClassificationRequest,
        classification: ClassificationResult,
        context: ToolRoutingContext,
    ) -> ToolRoutingOutcome:
        try:
            request = ClassificationRequest.model_validate(plain_data(request))
            classification = ClassificationResult.model_validate(
                plain_data(classification)
            )
            context = ToolRoutingContext.model_validate(plain_data(context))
            decision = apply_classification_policy(
                request, classification, context.policy
            )
        except (ValidationError, ValueError, TypeError):
            return ToolRoutingOutcome(
                status="failed",
                reason="invalid_request",
            )

        route = decision.route

        if route == ClassificationRoute.ESCALATE:
            return ToolRoutingOutcome(
                status="handoff_required",
                reason="mandatory_escalation",
                route=route,
            )

        if route == ClassificationRoute.CLARIFY:
            return ToolRoutingOutcome(
                status="clarification_required",
                reason="clarification_required",
                route=route,
            )

        primary = (
            ToolName.RETRIEVAL
            if route == ClassificationRoute.KNOWLEDGE
            else ToolName.SUBSCRIPTION
        )

        # When requested, verify history access before reading other data.
        plan = (ToolName.HISTORY, primary) if context.include_history else (primary,)

        # Preflight the whole plan: do not spend part of an insufficient budget.
        if len(plan) > self._max_calls:
            return ToolRoutingOutcome(
                status="failed",
                reason="budget_exceeded",
                route=route,
            )

        attempted = []
        results = {}

        for name in plan:
            attempted.append(name)

            try:
                raw = self._invoke(name, request, context)
            except Exception:
                # Tool boundary: no exception text, automatic retry, or fallback.
                return self._failure(route, attempted, "tool_exception")

            try:
                result = self._validate_result(name, raw, request, context)
            except (ValidationError, ValueError, TypeError, AttributeError):
                return self._failure(route, attempted, "invalid_tool_result")

            if result.status in {"error", "unavailable"}:
                return self._failure(route, attempted, "tool_failed")

            results[name.value] = result

        return ToolRoutingOutcome(
            status="tools_completed",
            reason="tools_completed",
            route=route,
            attempted_tools=tuple(attempted),
            **results,
        )

    @staticmethod
    def _failure(route, attempted, reason):
        return ToolRoutingOutcome(
            status="failed",
            reason=reason,
            route=route,
            attempted_tools=tuple(attempted),
        )

    def _invoke(self, name, request, context):
        if name == ToolName.RETRIEVAL:
            return self._retriever.retrieve(
                RetrievalQuery(
                    query=request.message,
                    top_k=3,
                    min_similarity=0.5,
                )
            )

        if name == ToolName.SUBSCRIPTION:
            return self._subscription.lookup(
                SubscriptionLookupContext(
                    authenticated_user_id=context.authenticated_user_id,
                    ticket_id=context.ticket_id,
                )
            )

        if name == ToolName.HISTORY:
            return self._history.lookup(
                TicketHistoryContext(
                    authenticated_user_id=context.authenticated_user_id,
                    ticket_id=context.ticket_id,
                ),
                TicketHistoryQuery(limit=5),
            )

        raise ValueError("Tool is not allowlisted.")

    @staticmethod
    def _validate_result(name, raw, request, context):
        result_type = {
            ToolName.RETRIEVAL: RetrievalResult,
            ToolName.SUBSCRIPTION: SubscriptionLookupResult,
            ToolName.HISTORY: TicketHistoryResult,
        }[name]

        adapter = TypeAdapter(result_type)
        result = adapter.validate_python(plain_data(raw))

        # Limit retained output. This is not a network download-size limit.
        if len(adapter.dump_json(result)) > 64_000:
            raise InvalidToolResult("Tool output exceeds the retention budget.")

        if name == ToolName.RETRIEVAL:
            if result.query != request.message:
                raise InvalidToolResult("Retrieval query mismatch.")
            if len(result.hits) > 3:
                raise InvalidToolResult("Too many retrieval hits.")
            if any(hit.similarity < 0.5 for hit in result.hits):
                raise InvalidToolResult("Hit below the configured threshold.")

        elif name == ToolName.SUBSCRIPTION and result.status == "ok":
            if result.subscription.customer_id != context.expected_customer_id:
                raise InvalidToolResult("Subscription customer mismatch.")

        elif name == ToolName.HISTORY and result.status == "ok":
            ids = [item.ticket_id for item in result.items]
            if (
                result.customer_id != context.expected_customer_id
                or len(ids) > 5
                or len(ids) != len(set(ids))
                or context.ticket_id in ids
            ):
                raise InvalidToolResult("History scope or bounds mismatch.")

        return result
