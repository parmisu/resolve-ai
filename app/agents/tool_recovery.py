"""Bounded retries and explicit recovery routes for read-only tools."""

import time
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.agents.classification_policy import apply_classification_policy
from app.agents.classification_schemas import (
    ClassificationRequest,
    ClassificationResult,
    ClassificationRoute,
)
from app.agents.tool_routing import (
    PolicyToolRouter,
    ToolName,
    ToolRoutingContext,
    ToolRoutingOutcome,
    plain_data,
)


class ToolRecoveryPolicy(BaseModel):
    """Application configuration, never model-controlled."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_attempts_per_tool: int = Field(default=2, strict=True, ge=1, le=2)
    max_total_attempts: int = Field(default=4, strict=True, ge=1, le=4)
    retry_delay_seconds: float = Field(
        default=0.25,
        strict=True,
        ge=0,
        le=2,
        allow_inf_nan=False,
    )
    execution_budget_seconds: float = Field(
        default=180.0,
        strict=True,
        gt=0,
        le=600,
        allow_inf_nan=False,
    )


class ToolExecutionError(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: Literal[
        "invalid_request",
        "attempt_budget_exhausted",
        "deadline_exceeded",
        "dependency_timeout",
        "dependency_connection_failed",
        "tool_failed",
        "tool_exception",
        "invalid_tool_result",
    ]
    tool: ToolName | None = None
    attempts_used: int = Field(strict=True, ge=0, le=4)
    retryable: bool = Field(default=False, strict=True)

    # Populated only from validated tool error codes, never exception text.
    source_code: str | None = Field(default=None, max_length=80)


class RecoveredToolOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    outcome: ToolRoutingOutcome
    attempts_used: int = Field(strict=True, ge=0, le=4)
    errors: tuple[ToolExecutionError, ...] = Field(default=(), max_length=8)
    fallback_route: Literal["none", "human_review", "stop"]
    requires_human_review: Literal[True] = True


class ResilientPolicyToolRouter(PolicyToolRouter):
    """Retry selected transient failures without restarting successful tools.

    The execution budget is cooperative: late results are discarded.
    It does not forcibly cancel synchronous calls already in progress.
    """

    def __init__(
        self,
        *,
        retriever,
        subscription,
        history,
        policy: ToolRecoveryPolicy | None = None,
        clock=time.monotonic,
        sleeper=time.sleep,
    ):
        super().__init__(
            retriever=retriever,
            subscription=subscription,
            history=history,
            max_calls=2,
        )
        supplied_policy = policy if policy is not None else ToolRecoveryPolicy()
        self._recovery = ToolRecoveryPolicy.model_validate(plain_data(supplied_policy))
        self._clock = clock
        self._sleep = sleeper

    def execute(
        self,
        request: ClassificationRequest,
        classification: ClassificationResult,
        context: ToolRoutingContext,
    ) -> RecoveredToolOutcome:
        deadline = self._clock() + self._recovery.execution_budget_seconds
        attempted_tools = []
        attempts_used = 0
        errors = []
        results = {}
        route = None

        def error(code, tool=None, retryable=False, source_code=None):
            return ToolExecutionError(
                code=code,
                tool=tool,
                attempts_used=attempts_used,
                retryable=retryable,
                source_code=source_code,
            )

        def failed(detail, fallback="human_review", reason="tool_failed"):
            if detail is not None:
                errors.append(detail)
            return RecoveredToolOutcome(
                outcome=ToolRoutingOutcome(
                    status="failed",
                    reason=reason,
                    route=route,
                    attempted_tools=tuple(attempted_tools),
                ),
                attempts_used=attempts_used,
                errors=tuple(errors),
                fallback_route=fallback,
            )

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
            return failed(
                error("invalid_request"),
                fallback="stop",
                reason="invalid_request",
            )

        route = decision.route

        if route in {
            ClassificationRoute.ESCALATE,
            ClassificationRoute.CLARIFY,
        }:
            escalating = route == ClassificationRoute.ESCALATE
            return RecoveredToolOutcome(
                outcome=ToolRoutingOutcome(
                    status=(
                        "handoff_required" if escalating else "clarification_required"
                    ),
                    reason=(
                        "mandatory_escalation"
                        if escalating
                        else "clarification_required"
                    ),
                    route=route,
                ),
                attempts_used=0,
                fallback_route="human_review" if escalating else "none",
            )

        primary = (
            ToolName.RETRIEVAL
            if route == ClassificationRoute.KNOWLEDGE
            else ToolName.SUBSCRIPTION
        )
        plan = (ToolName.HISTORY, primary) if context.include_history else (primary,)

        if len(plan) > self._recovery.max_total_attempts:
            return failed(
                error("attempt_budget_exhausted"),
                reason="budget_exceeded",
            )

        for position, name in enumerate(plan):
            remaining_tools = len(plan) - position - 1

            for tool_attempt in range(1, self._recovery.max_attempts_per_tool + 1):
                if self._clock() >= deadline:
                    return failed(error("deadline_exceeded", name))

                if attempts_used >= self._recovery.max_total_attempts:
                    return failed(
                        error("attempt_budget_exhausted", name),
                        reason="budget_exceeded",
                    )

                if name not in attempted_tools:
                    attempted_tools.append(name)
                attempts_used += 1

                problem = None
                fallback = "human_review"
                result = None

                try:
                    raw = self._invoke(name, request, context)
                except (httpx.TimeoutException, TimeoutError):
                    problem = error("dependency_timeout", name, retryable=True)
                except httpx.ConnectError:
                    problem = error(
                        "dependency_connection_failed", name, retryable=True
                    )
                except Exception:
                    problem = error("tool_exception", name)

                # Even a successful response is rejected if it arrived too late.
                if self._clock() >= deadline:
                    return failed(error("deadline_exceeded", name))

                if problem is None:
                    try:
                        result = self._validate_result(name, raw, request, context)
                    except (
                        ValidationError,
                        ValueError,
                        TypeError,
                        AttributeError,
                    ):
                        return failed(
                            error("invalid_tool_result", name),
                            fallback="stop",
                            reason="invalid_tool_result",
                        )

                    if self._clock() >= deadline:
                        return failed(error("deadline_exceeded", name))

                    if result.status in {"error", "unavailable"}:
                        source_code = (
                            result.code if result.status == "error" else result.reason
                        )

                        # Broad "unavailable" errors are deliberately not retried.
                        retryable = source_code == "database_timeout"
                        problem = error(
                            ("dependency_timeout" if retryable else "tool_failed"),
                            name,
                            retryable=retryable,
                            source_code=source_code,
                        )

                        if source_code in {
                            "access_denied",
                            "invalid_request",
                            "environment_not_allowed",
                        }:
                            fallback = "stop"

                if problem is None:
                    results[name.value] = result
                    break

                errors.append(problem)

                if (
                    not problem.retryable
                    or tool_attempt == self._recovery.max_attempts_per_tool
                ):
                    return failed(None, fallback=fallback)

                # Keep one attempt available for each tool still in the plan.
                if (
                    attempts_used + 1 + remaining_tools
                    > self._recovery.max_total_attempts
                ):
                    return failed(
                        error("attempt_budget_exhausted", name),
                        reason="budget_exceeded",
                    )

                remaining_time = deadline - self._clock()
                if remaining_time <= 0:
                    return failed(error("deadline_exceeded", name))

                delay = min(
                    self._recovery.retry_delay_seconds,
                    remaining_time,
                )
                if delay > 0:
                    self._sleep(delay)

        if self._clock() >= deadline:
            return failed(error("deadline_exceeded"))

        return RecoveredToolOutcome(
            outcome=ToolRoutingOutcome(
                status="tools_completed",
                reason="tools_completed",
                route=route,
                attempted_tools=tuple(attempted_tools),
                **results,
            ),
            attempts_used=attempts_used,
            errors=tuple(errors),
            fallback_route="none",
        )
