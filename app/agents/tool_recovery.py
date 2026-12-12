"""Bounded retries and explicit recovery routes for read-only tools."""

import time
from collections.abc import Callable
from typing import Literal
from uuid import UUID, uuid4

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
from app.audit import persist_tool_event
from app.models.audit import TicketAuditEvent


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
    audit_run_id: UUID | None = None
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
        audit_sink: Callable[[TicketAuditEvent], None] = persist_tool_event,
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
        self._audit_sink = audit_sink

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
        run_id = None

        def audit(event_key, event_type, **details):
            self._audit_sink(
                TicketAuditEvent(
                    ticket_id=context.ticket_id,
                    run_id=run_id,
                    event_key=event_key,
                    event_type=event_type,
                    details=details,
                )
            )

        def complete(outcome, fallback):
            if run_id is not None:
                audit(
                    "finished",
                    "router_transition",
                    from_state="running",
                    to_state=outcome.status,
                    route=route.value,
                    reason=outcome.reason,
                    fallback_route=fallback,
                    attempts_used=attempts_used,
                )
            return RecoveredToolOutcome(
                outcome=outcome,
                audit_run_id=run_id,
                attempts_used=attempts_used,
                errors=tuple(errors),
                fallback_route=fallback,
            )

        def finish_attempt(name, tool_attempt, started_at, *, status, problem=None):
            audit(
                f"attempt:{attempts_used}:finished",
                "tool_attempt_finished",
                tool=name.value,
                tool_attempt=tool_attempt,
                attempt=attempts_used,
                duration_ms=max(0, round((self._clock() - started_at) * 1000)),
                outcome=status,
                error_code=problem.code if problem is not None else None,
                source_code=problem.source_code if problem is not None else None,
                retryable=problem.retryable if problem is not None else False,
            )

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
            return complete(
                ToolRoutingOutcome(
                    status="failed",
                    reason=reason,
                    route=route,
                    attempted_tools=tuple(attempted_tools),
                ),
                fallback,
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
        run_id = uuid4()
        audit(
            "started",
            "router_transition",
            from_state=None,
            to_state="running",
            route=route.value,
            actor_id=str(context.authenticated_user_id),
        )

        if route in {
            ClassificationRoute.ESCALATE,
            ClassificationRoute.CLARIFY,
        }:
            escalating = route == ClassificationRoute.ESCALATE
            return complete(
                ToolRoutingOutcome(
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
                "human_review" if escalating else "none",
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

                audit(
                    f"attempt:{attempts_used}:started",
                    "tool_attempt_started",
                    tool=name.value,
                    tool_attempt=tool_attempt,
                    attempt=attempts_used,
                )
                started_at = self._clock()
                if started_at >= deadline:
                    detail = error("deadline_exceeded", name)
                    finish_attempt(
                        name, tool_attempt, started_at, status="skipped", problem=detail
                    )
                    return failed(detail)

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
                    detail = error("deadline_exceeded", name)
                    finish_attempt(
                        name, tool_attempt, started_at, status="error", problem=detail
                    )
                    return failed(detail)

                if problem is None:
                    try:
                        result = self._validate_result(name, raw, request, context)
                    except (
                        ValidationError,
                        ValueError,
                        TypeError,
                        AttributeError,
                    ):
                        detail = error("invalid_tool_result", name)
                        finish_attempt(
                            name,
                            tool_attempt,
                            started_at,
                            status="error",
                            problem=detail,
                        )
                        return failed(
                            detail, fallback="stop", reason="invalid_tool_result"
                        )

                    if self._clock() >= deadline:
                        detail = error("deadline_exceeded", name)
                        finish_attempt(
                            name,
                            tool_attempt,
                            started_at,
                            status="error",
                            problem=detail,
                        )
                        return failed(detail)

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
                    finish_attempt(name, tool_attempt, started_at, status=result.status)
                    results[name.value] = result
                    break

                finish_attempt(
                    name, tool_attempt, started_at, status="error", problem=problem
                )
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

        return complete(
            ToolRoutingOutcome(
                status="tools_completed",
                reason="tools_completed",
                route=route,
                attempted_tools=tuple(attempted_tools),
                **results,
            ),
            "none",
        )
