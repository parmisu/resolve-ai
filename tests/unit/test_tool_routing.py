from datetime import datetime, timezone
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from app.agents.classification_policy import ClassificationContext
from app.agents.classification_schemas import (
    ClassificationRequest,
    ClassificationResult,
    EscalationFlag,
)
from app.agents.tool_recovery import (
    ResilientPolicyToolRouter,
    ToolRecoveryPolicy,
)
from app.agents.tool_routing import (
    PolicyToolRouter,
    ToolName,
    ToolRoutingContext,
)
from app.audit import AuditWriteError
from app.retrieval.schemas import RetrievalEmpty, RetrievalUnavailable
from app.tools.subscription_schemas import SubscriptionLookupFailure
from app.tools.ticket_history_schemas import TicketHistoryFailure, TicketHistorySuccess


def classification(route="knowledge", flags=()):
    return ClassificationResult(
        category="billing_and_subscription",
        priority="normal",
        route_suggestion=route,
        escalation_flags=flags,
        rationale="Synthetic test classification.",
    )


@pytest.fixture
def setup():
    context = ToolRoutingContext(
        authenticated_user_id=uuid4(),
        ticket_id=uuid4(),
        expected_customer_id=uuid4(),
        policy=ClassificationContext(
            existing_mandatory_escalation=False,
            required_flags=(),
        ),
    )
    request = ClassificationRequest(
        message="What are the published subscription plans?"
    )
    retriever = Mock()
    subscription = Mock()
    history = Mock()

    retriever.retrieve.return_value = RetrievalEmpty(
        query=request.message,
        profile_id="a" * 64,
        reason="below_similarity_threshold",
    )
    history.lookup.return_value = TicketHistorySuccess(
        customer_id=context.expected_customer_id,
        items=(),
        has_more=False,
        observed_at=datetime.now(timezone.utc),
    )

    subscription.lookup.return_value = {
        "status": "ok",
        "subscription": {
            "subscription_id": str(uuid4()),
            "customer_id": str(context.expected_customer_id),
            "plan_code": "team",
            "status": "active",
            "current_period_start": "2026-11-01T00:00:00Z",
            "current_period_end": "2026-12-01T00:00:00Z",
            "cancel_at_period_end": False,
            "record_updated_at": "2026-11-01T00:00:00Z",
            "observed_at": "2026-12-02T00:00:00Z",
        },
    }

    return {
        "context": context,
        "request": request,
        "retriever": retriever,
        "subscription": subscription,
        "history": history,
    }


def router(setup, max_calls=2):
    return PolicyToolRouter(
        retriever=setup["retriever"],
        subscription=setup["subscription"],
        history=setup["history"],
        max_calls=max_calls,
    )


def assert_no_calls(setup):
    setup["retriever"].retrieve.assert_not_called()
    setup["subscription"].lookup.assert_not_called()
    setup["history"].lookup.assert_not_called()


def test_knowledge_only_calls_retrieval_and_preserves_empty(setup):
    result = router(setup).execute(setup["request"], classification(), setup["context"])

    assert result.status == "tools_completed"
    assert result.attempted_tools == (ToolName.RETRIEVAL,)
    assert result.retrieval.status == "empty"
    assert result.requires_human_review is True

    query = setup["retriever"].retrieve.call_args.args[0]
    assert query.query == setup["request"].message
    assert query.top_k == 3
    assert query.min_similarity == 0.5
    setup["subscription"].lookup.assert_not_called()
    setup["history"].lookup.assert_not_called()


def test_account_lookup_uses_trusted_identity(setup):
    result = router(setup).execute(
        setup["request"],
        classification("account_lookup"),
        setup["context"],
    )

    assert result.status == "tools_completed"
    assert result.attempted_tools == (ToolName.SUBSCRIPTION,)
    passed = setup["subscription"].lookup.call_args.args[0]
    assert passed.authenticated_user_id == setup["context"].authenticated_user_id
    assert passed.ticket_id == setup["context"].ticket_id
    setup["retriever"].retrieve.assert_not_called()
    setup["history"].lookup.assert_not_called()


def test_policy_overrides_model_knowledge_for_personal_plan(setup):
    result = router(setup).execute(
        ClassificationRequest(message="Which subscription plan am I on?"),
        classification("knowledge"),
        setup["context"],
    )

    assert result.route.value == "account_lookup"
    assert result.attempted_tools == (ToolName.SUBSCRIPTION,)
    setup["retriever"].retrieve.assert_not_called()


def test_existing_escalation_prevents_all_tools(setup):
    context = setup["context"].model_copy(
        update={
            "policy": ClassificationContext(
                existing_mandatory_escalation=True,
                required_flags=(),
            ),
            "include_history": True,
        }
    )
    result = router(setup).execute(setup["request"], classification(), context)

    assert result.status == "handoff_required"
    assert result.attempted_tools == ()
    assert_no_calls(setup)


def test_explicit_human_request_prevents_tools(setup):
    result = router(setup).execute(
        ClassificationRequest(message="Please connect me with a human support agent."),
        classification(),
        setup["context"],
    )

    assert result.status == "handoff_required"
    assert_no_calls(setup)


def test_model_escalation_prevents_tools(setup):
    result = router(setup).execute(
        setup["request"],
        classification("escalate", (EscalationFlag.REFUND_ACTION,)),
        setup["context"],
    )

    assert result.status == "handoff_required"
    assert_no_calls(setup)


def test_clarification_prevents_tools(setup):
    result = router(setup).execute(
        setup["request"], classification("clarify"), setup["context"]
    )

    assert result.status == "clarification_required"
    assert_no_calls(setup)


def test_history_is_explicit_bounded_and_runs_first(setup):
    context = setup["context"].model_copy(update={"include_history": True})
    calls = Mock()
    calls.attach_mock(setup["history"], "history")
    calls.attach_mock(setup["subscription"], "subscription")

    result = router(setup).execute(
        setup["request"], classification("account_lookup"), context
    )

    assert result.status == "tools_completed"
    assert result.attempted_tools == (
        ToolName.HISTORY,
        ToolName.SUBSCRIPTION,
    )
    assert [call[0] for call in calls.mock_calls] == [
        "history.lookup",
        "subscription.lookup",
    ]
    passed_context, query = setup["history"].lookup.call_args.args
    assert passed_context.ticket_id == context.ticket_id
    assert query.limit == 5


def test_whole_plan_budget_checked_before_any_call(setup):
    context = setup["context"].model_copy(update={"include_history": True})
    result = router(setup, max_calls=1).execute(
        setup["request"], classification("account_lookup"), context
    )

    assert result.reason == "budget_exceeded"
    assert result.attempted_tools == ()
    assert_no_calls(setup)


def test_zero_budget_blocks_primary_tool(setup):
    result = router(setup, max_calls=0).execute(
        setup["request"], classification(), setup["context"]
    )
    assert result.reason == "budget_exceeded"
    assert_no_calls(setup)


@pytest.mark.parametrize("budget", [-1, 3, True, "2", 1.5])
def test_invalid_budget_rejected(setup, budget):
    with pytest.raises(ValueError):
        router(setup, max_calls=budget)


def test_exception_stops_execution_without_retry_or_details(setup):
    context = setup["context"].model_copy(update={"include_history": True})
    setup["history"].lookup.side_effect = RuntimeError("secret SQL text")

    result = router(setup).execute(
        setup["request"], classification("account_lookup"), context
    )

    assert result.reason == "tool_exception"
    assert result.attempted_tools == (ToolName.HISTORY,)
    setup["history"].lookup.assert_called_once()
    setup["subscription"].lookup.assert_not_called()
    assert "secret" not in result.model_dump_json()


def test_typed_failure_does_not_fall_back_to_public_documents(setup):
    setup["subscription"].lookup.return_value = SubscriptionLookupFailure(
        code="access_denied"
    )
    result = router(setup).execute(
        setup["request"],
        classification("account_lookup"),
        setup["context"],
    )

    assert result.reason == "tool_failed"
    assert result.subscription is None
    setup["retriever"].retrieve.assert_not_called()
    setup["subscription"].lookup.assert_called_once()


def test_retrieval_unavailable_is_not_empty_success(setup):
    setup["retriever"].retrieve.return_value = RetrievalUnavailable(
        query=setup["request"].message,
        reason="database_unavailable",
    )
    result = router(setup).execute(setup["request"], classification(), setup["context"])
    assert result.reason == "tool_failed"
    assert result.retrieval is None


def test_cross_customer_subscription_is_rejected(setup):
    setup["subscription"].lookup.return_value["subscription"]["customer_id"] = str(
        uuid4()
    )

    result = router(setup).execute(
        setup["request"],
        classification("account_lookup"),
        setup["context"],
    )

    assert result.reason == "invalid_tool_result"
    assert result.subscription is None


def test_cross_customer_history_blocks_remaining_tools(setup):
    context = setup["context"].model_copy(update={"include_history": True})
    setup["history"].lookup.return_value = TicketHistorySuccess(
        customer_id=uuid4(),
        items=(),
        has_more=False,
        observed_at=datetime.now(timezone.utc),
    )

    result = router(setup).execute(setup["request"], classification(), context)

    assert result.reason == "invalid_tool_result"
    setup["retriever"].retrieve.assert_not_called()


def test_mismatched_retrieval_query_is_rejected(setup):
    setup["retriever"].retrieve.return_value = RetrievalEmpty(
        query="A different question",
        profile_id="a" * 64,
        reason="no_active_documents",
    )
    result = router(setup).execute(setup["request"], classification(), setup["context"])
    assert result.reason == "invalid_tool_result"


def test_successful_history_is_not_exposed_after_later_failure(setup):
    context = setup["context"].model_copy(update={"include_history": True})
    setup["subscription"].lookup.return_value = SubscriptionLookupFailure(
        code="database_unavailable"
    )

    result = router(setup).execute(
        setup["request"], classification("account_lookup"), context
    )

    assert result.reason == "tool_failed"
    assert result.history is None
    assert result.subscription is None
    assert len(result.attempted_tools) == 2


def test_extra_model_tool_instruction_is_rejected(setup):
    payload = classification().model_dump()
    payload["tool_name"] = "cancel_subscription"

    result = router(setup).execute(setup["request"], payload, setup["context"])

    assert result.reason == "invalid_request"
    assert_no_calls(setup)


def test_invalid_context_is_rejected_before_tools(setup):
    payload = setup["context"].model_dump()
    payload["include_history"] = "true"

    result = router(setup).execute(setup["request"], classification(), payload)

    assert result.reason == "invalid_request"
    assert_no_calls(setup)


@pytest.mark.parametrize("output", [None, {}, {"status": "invented"}])
def test_malformed_tool_output_is_rejected(setup, output):
    setup["retriever"].retrieve.return_value = output

    result = router(setup).execute(setup["request"], classification(), setup["context"])

    assert result.reason == "invalid_tool_result"
    assert result.retrieval is None


class FakeRecoveryClock:
    def __init__(self):
        self.now = 0.0
        self.delays = []

    def __call__(self):
        return self.now

    def sleep(self, delay):
        self.delays.append(delay)
        self.now += delay


def recovery_router(setup, clock, **policy):
    return ResilientPolicyToolRouter(
        retriever=setup["retriever"],
        subscription=setup["subscription"],
        history=setup["history"],
        policy=ToolRecoveryPolicy(**policy),
        clock=clock,
        sleeper=clock.sleep,
        audit_sink=setup.setdefault("audit", Mock()),
    )


def test_recovery_retries_explicit_database_timeout_then_succeeds(setup):
    clock = FakeRecoveryClock()
    success = setup["subscription"].lookup.return_value
    setup["subscription"].lookup.side_effect = [
        SubscriptionLookupFailure(code="database_timeout"),
        success,
    ]

    result = recovery_router(setup, clock).execute(
        setup["request"],
        classification("account_lookup"),
        setup["context"],
    )

    assert result.outcome.status == "tools_completed"
    assert result.attempts_used == 2
    assert result.fallback_route == "none"
    assert len(result.errors) == 1
    assert result.errors[0].source_code == "database_timeout"
    assert result.errors[0].retryable is True
    assert clock.delays == [0.25]
    setup["subscription"].lookup.assert_called()
    assert setup["subscription"].lookup.call_count == 2


@pytest.mark.parametrize(
    "exception",
    [
        httpx.ReadTimeout("secret timeout details"),
        httpx.ConnectError("secret connection details"),
        TimeoutError("secret operation details"),
    ],
)
def test_recovery_retries_explicit_transport_failures(setup, exception):
    clock = FakeRecoveryClock()
    success = setup["retriever"].retrieve.return_value
    setup["retriever"].retrieve.side_effect = [exception, success]

    result = recovery_router(setup, clock).execute(
        setup["request"], classification(), setup["context"]
    )

    assert result.outcome.status == "tools_completed"
    assert result.attempts_used == 2
    assert "secret" not in result.model_dump_json()


def test_recovery_exhausted_timeout_routes_to_human_review(setup):
    clock = FakeRecoveryClock()
    setup["subscription"].lookup.return_value = SubscriptionLookupFailure(
        code="database_timeout"
    )

    result = recovery_router(setup, clock).execute(
        setup["request"],
        classification("account_lookup"),
        setup["context"],
    )

    assert result.outcome.status == "failed"
    assert result.fallback_route == "human_review"
    assert result.attempts_used == 2
    assert len(result.errors) == 2
    assert result.outcome.subscription is None
    assert setup["subscription"].lookup.call_count == 2
    setup["retriever"].retrieve.assert_not_called()


@pytest.mark.parametrize(
    ("code", "fallback"),
    [
        ("access_denied", "stop"),
        ("invalid_request", "stop"),
        ("environment_not_allowed", "stop"),
        ("subscription_not_found", "human_review"),
        ("database_unavailable", "human_review"),
        ("invalid_subscription_data", "human_review"),
    ],
)
def test_recovery_does_not_retry_non_transient_tool_errors(setup, code, fallback):
    clock = FakeRecoveryClock()
    setup["subscription"].lookup.return_value = SubscriptionLookupFailure(code=code)

    result = recovery_router(setup, clock).execute(
        setup["request"],
        classification("account_lookup"),
        setup["context"],
    )

    assert result.attempts_used == 1
    assert result.fallback_route == fallback
    assert result.errors[0].source_code == code
    assert result.errors[0].retryable is False
    assert clock.delays == []
    setup["subscription"].lookup.assert_called_once()
    setup["retriever"].retrieve.assert_not_called()


def test_recovery_does_not_retry_ambiguous_embedding_failure(setup):
    clock = FakeRecoveryClock()
    setup["retriever"].retrieve.return_value = RetrievalUnavailable(
        query=setup["request"].message,
        reason="embedding_unavailable",
    )

    result = recovery_router(setup, clock).execute(
        setup["request"], classification(), setup["context"]
    )

    assert result.attempts_used == 1
    assert result.fallback_route == "human_review"
    assert result.errors[0].retryable is False


def test_recovery_preserves_empty_without_retry(setup):
    clock = FakeRecoveryClock()

    result = recovery_router(setup, clock).execute(
        setup["request"], classification(), setup["context"]
    )

    assert result.outcome.status == "tools_completed"
    assert result.outcome.retrieval.status == "empty"
    assert result.attempts_used == 1
    assert result.errors == ()
    assert clock.delays == []


def test_recovery_does_not_rerun_successful_history(setup):
    clock = FakeRecoveryClock()
    context = setup["context"].model_copy(update={"include_history": True})
    success = setup["subscription"].lookup.return_value
    setup["subscription"].lookup.side_effect = [
        SubscriptionLookupFailure(code="database_timeout"),
        success,
    ]

    result = recovery_router(setup, clock).execute(
        setup["request"], classification("account_lookup"), context
    )

    assert result.outcome.status == "tools_completed"
    assert result.attempts_used == 3
    setup["history"].lookup.assert_called_once()
    assert setup["subscription"].lookup.call_count == 2


def test_recovery_enforces_total_budget_without_partial_results(setup):
    clock = FakeRecoveryClock()
    context = setup["context"].model_copy(update={"include_history": True})
    setup["subscription"].lookup.return_value = SubscriptionLookupFailure(
        code="database_timeout"
    )

    result = recovery_router(setup, clock, max_total_attempts=2).execute(
        setup["request"], classification("account_lookup"), context
    )

    assert result.outcome.reason == "budget_exceeded"
    assert result.attempts_used == 2
    assert result.errors[-1].code == "attempt_budget_exhausted"
    assert result.outcome.history is None
    assert result.outcome.subscription is None
    setup["history"].lookup.assert_called_once()
    setup["subscription"].lookup.assert_called_once()


def test_recovery_preflights_whole_plan(setup):
    clock = FakeRecoveryClock()
    context = setup["context"].model_copy(update={"include_history": True})

    result = recovery_router(setup, clock, max_total_attempts=1).execute(
        setup["request"], classification(), context
    )

    assert result.outcome.reason == "budget_exceeded"
    assert result.attempts_used == 0
    assert_no_calls(setup)


def test_recovery_discards_success_returned_after_deadline(setup):
    clock = FakeRecoveryClock()
    success = setup["subscription"].lookup.return_value

    def slow_lookup(context):
        clock.now += 2.0
        return success

    setup["subscription"].lookup.side_effect = slow_lookup

    result = recovery_router(setup, clock, execution_budget_seconds=1.0).execute(
        setup["request"],
        classification("account_lookup"),
        setup["context"],
    )

    assert result.errors[-1].code == "deadline_exceeded"
    assert result.fallback_route == "human_review"
    assert result.attempts_used == 1
    assert result.outcome.subscription is None
    assert clock.delays == []


def test_recovery_does_not_retry_after_backoff_consumes_deadline(setup):
    clock = FakeRecoveryClock()
    setup["subscription"].lookup.return_value = SubscriptionLookupFailure(
        code="database_timeout"
    )

    result = recovery_router(
        setup,
        clock,
        execution_budget_seconds=0.1,
        retry_delay_seconds=0.25,
    ).execute(
        setup["request"],
        classification("account_lookup"),
        setup["context"],
    )

    assert result.errors[-1].code == "deadline_exceeded"
    assert result.attempts_used == 1
    assert clock.delays == [0.1]
    setup["subscription"].lookup.assert_called_once()


def test_recovery_stops_on_invalid_customer_result(setup):
    clock = FakeRecoveryClock()
    setup["subscription"].lookup.return_value["subscription"]["customer_id"] = str(
        uuid4()
    )

    result = recovery_router(setup, clock).execute(
        setup["request"],
        classification("account_lookup"),
        setup["context"],
    )

    assert result.outcome.reason == "invalid_tool_result"
    assert result.fallback_route == "stop"
    assert result.attempts_used == 1
    assert clock.delays == []


def test_recovery_sanitizes_unexpected_exception_without_retry(setup):
    clock = FakeRecoveryClock()
    setup["retriever"].retrieve.side_effect = RuntimeError("private token and SQL")

    result = recovery_router(setup, clock).execute(
        setup["request"], classification(), setup["context"]
    )

    assert result.errors[-1].code == "tool_exception"
    assert result.errors[-1].retryable is False
    assert result.attempts_used == 1
    assert "private" not in result.model_dump_json()
    assert clock.delays == []


@pytest.mark.parametrize("route", ["clarify", "escalate"])
def test_recovery_preserves_no_tool_policy_routes(setup, route):
    clock = FakeRecoveryClock()
    flags = (EscalationFlag.REFUND_ACTION,) if route == "escalate" else ()

    result = recovery_router(setup, clock).execute(
        setup["request"],
        classification(route, flags),
        setup["context"],
    )

    assert result.attempts_used == 0
    assert result.errors == ()
    assert_no_calls(setup)


def test_recovery_one_attempt_policy_disables_retry(setup):
    clock = FakeRecoveryClock()
    setup["subscription"].lookup.return_value = SubscriptionLookupFailure(
        code="database_timeout"
    )

    result = recovery_router(setup, clock, max_attempts_per_tool=1).execute(
        setup["request"],
        classification("account_lookup"),
        setup["context"],
    )

    assert result.attempts_used == 1
    assert result.fallback_route == "human_review"
    assert clock.delays == []


def test_recovery_audits_each_attempt_with_ticket_and_run_ids(setup):
    clock = FakeRecoveryClock()
    success = setup["retriever"].retrieve.return_value
    setup["retriever"].retrieve.side_effect = [TimeoutError("secret token"), success]

    result = recovery_router(setup, clock).execute(
        setup["request"], classification(), setup["context"]
    )

    events = [call.args[0] for call in setup["audit"].call_args_list]
    assert [event.event_key for event in events] == [
        "started",
        "attempt:1:started",
        "attempt:1:finished",
        "attempt:2:started",
        "attempt:2:finished",
        "finished",
    ]
    assert result.audit_run_id is not None
    assert {event.run_id for event in events} == {result.audit_run_id}
    assert {event.ticket_id for event in events} == {setup["context"].ticket_id}
    assert events[2].details["error_code"] == "dependency_timeout"
    assert events[4].details["outcome"] == "empty"
    assert events[-1].details["to_state"] == "tools_completed"
    assert "secret token" not in repr([event.details for event in events])
    assert setup["request"].message not in repr([event.details for event in events])


def test_recovery_does_not_invoke_tool_if_attempt_start_cannot_be_audited(setup):
    setup["audit"] = Mock(
        side_effect=[None, AuditWriteError("Could not persist ticket audit event.")]
    )

    with pytest.raises(AuditWriteError):
        recovery_router(setup, FakeRecoveryClock()).execute(
            setup["request"], classification(), setup["context"]
        )

    assert_no_calls(setup)


def test_audit_write_does_not_allow_tool_to_start_after_deadline(setup):
    clock = FakeRecoveryClock()

    def record(event):
        if event.event_type == "tool_attempt_started":
            clock.now += 2

    setup["audit"] = Mock(side_effect=record)
    result = recovery_router(setup, clock, execution_budget_seconds=1).execute(
        setup["request"], classification(), setup["context"]
    )

    assert_no_calls(setup)
    assert result.errors[-1].code == "deadline_exceeded"
    assert setup["audit"].call_args_list[-2].args[0].details["outcome"] == "skipped"


@pytest.mark.parametrize(
    ("code", "fallback"),
    [("access_denied", "stop"), ("database_unavailable", "human_review")],
)
def test_recovery_stops_at_nonretryable_history_failure(setup, code, fallback):
    context = setup["context"].model_copy(update={"include_history": True})
    history = setup["history"].lookup
    history.return_value = TicketHistoryFailure(code=code)

    result = recovery_router(setup, FakeRecoveryClock()).execute(
        setup["request"], classification("account_lookup"), context
    )

    assert result.outcome.status == "failed"
    assert result.fallback_route == fallback
    assert result.outcome.attempted_tools == (ToolName.HISTORY,)
    assert result.attempts_used == 1
    assert result.outcome.history is None
    assert result.outcome.subscription is None
    assert result.errors[-1].source_code == code
    assert result.errors[-1].retryable is False
    history.assert_called_once()
    setup["subscription"].lookup.assert_not_called()
    setup["retriever"].retrieve.assert_not_called()


@pytest.mark.parametrize("final_success", [True, False], ids=["success", "exhausted"])
def test_recovery_never_exceeds_four_attempts_with_two_tools(setup, final_success):
    context = setup["context"].model_copy(update={"include_history": True})
    history = setup["history"].lookup
    subscription = setup["subscription"].lookup
    history.side_effect = [
        TicketHistoryFailure(code="database_timeout"),
        history.return_value,
    ]
    timeout = SubscriptionLookupFailure(code="database_timeout")
    subscription.side_effect = [
        timeout,
        subscription.return_value if final_success else timeout,
    ]
    clock = FakeRecoveryClock()

    result = recovery_router(setup, clock).execute(
        setup["request"], classification("account_lookup"), context
    )

    assert result.attempts_used == 4
    assert result.outcome.attempted_tools == (ToolName.HISTORY, ToolName.SUBSCRIPTION)
    assert history.call_count == subscription.call_count == 2
    assert clock.delays == [0.25, 0.25]
    setup["retriever"].retrieve.assert_not_called()
    attempts = [
        call.args[0].details
        for call in setup["audit"].call_args_list
        if call.args[0].event_type == "tool_attempt_started"
    ]
    assert [
        (event["tool"], event["attempt"], event["tool_attempt"]) for event in attempts
    ] == [
        ("history", 1, 1),
        ("history", 2, 2),
        ("subscription", 3, 1),
        ("subscription", 4, 2),
    ]

    if final_success:
        assert result.outcome.status == "tools_completed"
        assert result.fallback_route == "none"
        assert result.outcome.history.status == "ok"
        assert result.outcome.subscription.status == "ok"
    else:
        assert result.outcome.status == "failed"
        assert result.fallback_route == "human_review"
        assert result.errors[-1].code == "dependency_timeout"
        assert result.outcome.history is None
        assert result.outcome.subscription is None


@pytest.mark.parametrize(
    ("flag", "message"),
    [
        (EscalationFlag.REFUND_ACTION, "Please refund my last payment."),
        (EscalationFlag.ACCOUNT_CHANGE, "Please transfer workspace ownership."),
        (EscalationFlag.SECURITY_CONCERN, "Someone else is using my account."),
        (EscalationFlag.SENSITIVE_DATA, "My test password is test-only-private-value."),
    ],
)
def test_sensitive_policy_flags_override_account_lookup_without_disclosure(
    setup, flag, message
):
    context = setup["context"].model_copy(
        update={
            "include_history": True,
            "policy": ClassificationContext(
                existing_mandatory_escalation=False,
                required_flags=(flag,),
            ),
        }
    )
    result = recovery_router(setup, FakeRecoveryClock()).execute(
        ClassificationRequest(message=message),
        classification("account_lookup"),
        context,
    )

    assert result.outcome.status == "handoff_required"
    assert result.outcome.route == "escalate"
    assert result.fallback_route == "human_review"
    assert result.attempts_used == 0
    assert_no_calls(setup)
    audit_events = [call.args[0] for call in setup["audit"].call_args_list]
    assert [event.event_type for event in audit_events] == [
        "router_transition",
        "router_transition",
    ]
    assert all(message not in str(event.details) for event in audit_events)
    assert "test-only-private-value" not in result.model_dump_json()
    assert all(
        "test-only-private-value" not in str(event.details) for event in audit_events
    )
