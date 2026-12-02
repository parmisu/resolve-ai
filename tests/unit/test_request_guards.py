import pytest

from app.agents.classification_schemas import EscalationFlag
from app.agents.request_guards import explicit_request_flags


@pytest.mark.parametrize(
    "message",
    [
        "Please connect me with a human support agent about my invoice.",
        "Could you transfer me to a human representative?",
        "I would like to speak to a human support agent.",
        "Can I talk with a human agent?",
    ],
)
def test_explicit_human_request(message):
    assert explicit_request_flags(message) == (EscalationFlag.HUMAN_REQUESTED,)


@pytest.mark.parametrize(
    "message",
    [
        "Could your support team move our workspace from Team to Starter?",
        "Please switch my plan to Team.",
        "Would you downgrade our subscription to Starter?",
        "Please cancel my TaskFlow subscription.",
    ],
)
def test_explicit_subscription_action(message):
    assert explicit_request_flags(message) == (EscalationFlag.ACCOUNT_CHANGE,)


@pytest.mark.parametrize(
    "message",
    [
        "What happens if I switch my plan to Team?",
        "How do I cancel my subscription?",
        "Do not cancel my subscription.",
        "Please don't transfer me to a human agent.",
        "A human support agent helped me yesterday.",
        "Can a human support agent access billing settings?",
        "Our workspace moved from Team to Starter last month.",
        "Please explain how to move our workspace from Team to Starter.",
    ],
)
def test_mentions_explanations_and_negations_do_not_trigger(message):
    assert explicit_request_flags(message) == ()
