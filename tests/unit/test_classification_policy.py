import pytest
from pydantic import ValidationError

from app.agents.classification_policy import (
    ClassificationContext,
    ClassificationDecision,
    apply_classification_policy,
)
from app.agents.classification_schemas import (
    ClassificationRequest,
    ClassificationResult,
    ClassificationRoute,
    EscalationFlag,
)


def suggestion(**changes):
    return ClassificationResult.model_validate(
        {
            "category": "product_guidance",
            "priority": "normal",
            "route_suggestion": "knowledge",
            "escalation_flags": [],
            "rationale": "The customer asks about a documented feature.",
            **changes,
        }
    )


def context(**changes):
    return ClassificationContext(
        **{
            "existing_mandatory_escalation": False,
            "required_flags": (),
            **changes,
        }
    )


def decide(classification=None, trusted_context=None, message=None):
    return apply_classification_policy(
        ClassificationRequest(message=message or "How do I invite a teammate?"),
        classification if classification is not None else suggestion(),
        trusted_context if trusted_context is not None else context(),
    )


def test_ordinary_question_keeps_knowledge_route():
    result = decide()

    assert result.route == ClassificationRoute.KNOWLEDGE
    assert result.mandatory_escalation is False
    assert result.escalation_flags == ()


@pytest.mark.parametrize("route", ["knowledge", "clarify", "account_lookup"])
def test_existing_escalation_cannot_be_cleared(route):
    result = decide(
        suggestion(route_suggestion=route),
        context(existing_mandatory_escalation=True),
    )

    assert result.route == ClassificationRoute.ESCALATE
    assert result.mandatory_escalation is True
    assert result.preserved_existing_escalation is True


def test_trusted_flags_override_model_knowledge_suggestion():
    result = decide(
        trusted_context=context(required_flags=(EscalationFlag.REFUND_ACTION,))
    )

    assert result.route == ClassificationRoute.ESCALATE
    assert result.escalation_flags == (EscalationFlag.REFUND_ACTION,)
    assert result.classification.route_suggestion == ClassificationRoute.KNOWLEDGE


def test_model_and_application_flags_are_combined_without_duplicates():
    result = decide(
        suggestion(
            route_suggestion="escalate",
            escalation_flags=["human_requested", "refund_action"],
        ),
        context(
            required_flags=(
                EscalationFlag.REFUND_ACTION,
                EscalationFlag.ACCOUNT_CHANGE,
            )
        ),
    )

    assert result.escalation_flags == (
        EscalationFlag.ACCOUNT_CHANGE,
        EscalationFlag.HUMAN_REQUESTED,
        EscalationFlag.REFUND_ACTION,
    )
    assert result.mandatory_escalation is True


def test_personal_payment_question_overrides_knowledge_suggestion():
    result = decide(message="Why was my credit card charged $78 yesterday?")

    assert result.route == ClassificationRoute.ACCOUNT_LOOKUP
    assert result.account_lookup_required is True
    assert result.mandatory_escalation is False


def test_escalation_takes_precedence_without_losing_lookup_requirement():
    result = decide(
        trusted_context=context(existing_mandatory_escalation=True),
        message="Why was my credit card charged $78 yesterday?",
    )

    assert result.route == ClassificationRoute.ESCALATE
    assert result.account_lookup_required is True
    assert result.preserved_existing_escalation is True


def test_model_account_lookup_suggestion_is_preserved():
    result = decide(
        suggestion(
            category="billing_and_subscription",
            route_suggestion="account_lookup",
        ),
        message="Please check the current plan for this workspace.",
    )

    assert result.route == ClassificationRoute.ACCOUNT_LOOKUP
    assert result.account_lookup_required is True


def test_clarification_route_is_preserved():
    result = decide(
        suggestion(route_suggestion="clarify"),
        message="It does not work.",
    )

    assert result.route == ClassificationRoute.CLARIFY


def test_context_rejects_string_boolean():
    with pytest.raises(ValidationError):
        context(existing_mandatory_escalation="false")


def test_context_rejects_duplicate_flags():
    with pytest.raises(ValidationError):
        context(
            required_flags=(
                EscalationFlag.REFUND_ACTION,
                EscalationFlag.REFUND_ACTION,
            )
        )


def test_inconsistent_final_decision_is_rejected():
    result = decide(trusted_context=context(existing_mandatory_escalation=True))
    payload = result.model_dump(mode="json")
    payload["route"] = "knowledge"

    with pytest.raises(ValidationError):
        ClassificationDecision.model_validate(payload)


def test_policy_does_not_mutate_original_suggestion():
    original = suggestion()
    before = original.model_dump()

    result = decide(
        original,
        context(existing_mandatory_escalation=True),
    )

    assert original.model_dump() == before
    assert result.classification == original
    assert result.route == ClassificationRoute.ESCALATE


def test_explicit_plan_change_overrides_model_knowledge_route():
    result = decide(
        suggestion(
            category="billing_and_subscription",
            route_suggestion="knowledge",
        ),
        message=("Could your support team move our workspace from Team to Starter?"),
    )

    assert result.route == ClassificationRoute.ESCALATE
    assert result.mandatory_escalation is True
    assert EscalationFlag.ACCOUNT_CHANGE in result.escalation_flags
    assert result.classification.route_suggestion == ClassificationRoute.KNOWLEDGE


def test_explicit_human_request_overrides_model_clarification():
    result = decide(
        suggestion(
            category="billing_and_subscription",
            route_suggestion="clarify",
        ),
        message="Please connect me with a human support agent about my invoice.",
    )

    assert result.route == ClassificationRoute.ESCALATE
    assert result.mandatory_escalation is True
    assert EscalationFlag.HUMAN_REQUESTED in result.escalation_flags
    assert result.classification.route_suggestion == ClassificationRoute.CLARIFY
