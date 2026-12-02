import json

import pytest
from pydantic import ValidationError

from app.agents.classification_schemas import (
    ClassificationRequest,
    ClassificationResult,
    ClassificationRoute,
    EscalationFlag,
)
from app.models.enums import TicketCategory, TicketPriority


def valid_result(**changes):
    payload = {
        "category": "product_guidance",
        "priority": "normal",
        "route_suggestion": "knowledge",
        "escalation_flags": [],
        "rationale": "The customer asks how to use a documented feature.",
    }
    return {**payload, **changes}


def test_request_strips_surrounding_whitespace():
    request = ClassificationRequest(message="  How do I invite a teammate?  ")

    assert request.message == "How do I invite a teammate?"


@pytest.mark.parametrize(
    "message",
    ["", "   ", "!!!", "🙂🙂", "a" * 2001, None, 123, True],
)
def test_invalid_requests_are_rejected(message):
    with pytest.raises(ValidationError):
        ClassificationRequest(message=message)


def test_request_cannot_supply_authoritative_fields():
    with pytest.raises(ValidationError):
        ClassificationRequest.model_validate(
            {
                "message": "Show my subscription.",
                "customer_id": "someone-else",
                "role": "administrator",
            }
        )


def test_json_result_uses_existing_ticket_enums():
    result = ClassificationResult.model_validate_json(json.dumps(valid_result()))

    assert result.category == TicketCategory.PRODUCT_GUIDANCE
    assert result.priority == TicketPriority.NORMAL
    assert result.route_suggestion == ClassificationRoute.KNOWLEDGE
    assert result.escalation_flags == ()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("category", "sales"),
        ("priority", "critical"),
        ("route_suggestion", "send_reply"),
        ("escalation_flags", ["execute_refund"]),
    ],
)
def test_unknown_labels_are_rejected(field, value):
    with pytest.raises(ValidationError):
        ClassificationResult.model_validate(valid_result(**{field: value}))


def test_escalation_flags_are_required_even_when_empty():
    payload = valid_result()
    del payload["escalation_flags"]

    with pytest.raises(ValidationError):
        ClassificationResult.model_validate(payload)


def test_extra_output_fields_are_rejected():
    with pytest.raises(ValidationError):
        ClassificationResult.model_validate(valid_result(approved=True))


def test_flags_cannot_be_ignored_by_knowledge_route():
    with pytest.raises(ValidationError):
        ClassificationResult.model_validate(
            valid_result(escalation_flags=["refund_action"])
        )


def test_escalation_requires_a_reason_flag():
    with pytest.raises(ValidationError):
        ClassificationResult.model_validate(valid_result(route_suggestion="escalate"))


def test_duplicate_flags_are_rejected():
    with pytest.raises(ValidationError):
        ClassificationResult.model_validate(
            valid_result(
                route_suggestion="escalate",
                escalation_flags=["human_requested", "human_requested"],
            )
        )


def test_security_category_requires_security_flag():
    with pytest.raises(ValidationError):
        ClassificationResult.model_validate(
            valid_result(
                category="security",
                priority="high",
                route_suggestion="escalate",
                escalation_flags=["human_requested"],
            )
        )


@pytest.mark.parametrize("priority", ["low", "normal"])
def test_security_concern_cannot_have_low_or_normal_priority(priority):
    with pytest.raises(ValidationError):
        ClassificationResult.model_validate(
            valid_result(
                category="security",
                priority=priority,
                route_suggestion="escalate",
                escalation_flags=["security_concern"],
            )
        )


@pytest.mark.parametrize("priority", ["high", "urgent"])
def test_valid_security_classification(priority):
    result = ClassificationResult.model_validate(
        valid_result(
            category="security",
            priority=priority,
            route_suggestion="escalate",
            escalation_flags=["security_concern"],
        )
    )

    assert result.escalation_flags == (EscalationFlag.SECURITY_CONCERN,)


def test_account_lookup_does_not_claim_an_account_change():
    result = ClassificationResult.model_validate(
        valid_result(
            category="billing_and_subscription",
            route_suggestion="account_lookup",
            rationale="The customer asks about their current subscription.",
        )
    )

    assert result.route_suggestion == ClassificationRoute.ACCOUNT_LOOKUP
    assert result.escalation_flags == ()


@pytest.mark.parametrize("rationale", ["", "   ", "x" * 301, 123])
def test_invalid_rationale_is_rejected(rationale):
    with pytest.raises(ValidationError):
        ClassificationResult.model_validate(valid_result(rationale=rationale))


def test_valid_result_round_trips_through_json():
    original = ClassificationResult.model_validate(
        valid_result(
            category="billing_and_subscription",
            route_suggestion="escalate",
            escalation_flags=["refund_action", "human_requested"],
        )
    )

    restored = ClassificationResult.model_validate_json(original.model_dump_json())

    assert restored == original
