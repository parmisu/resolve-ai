import pytest

from app.retrieval.request_scope import requires_account_lookup


@pytest.mark.parametrize(
    "query",
    [
        "Why was my credit card charged $78 for TaskFlow yesterday?",
        "Has my refund arrived?",
        "What is the status of our payment?",
        "Which plan am I currently on?",
        "Has my subscription been cancelled?",
    ],
)
def test_explicit_personal_facts_require_lookup(query):
    assert requires_account_lookup(query) is True


@pytest.mark.parametrize(
    "query",
    [
        "How much does the Team plan cost?",
        "Which payment methods does TaskFlow accept?",
        "How do I request a refund?",
        "How can I update my credit card?",
        "What happens when a subscription is cancelled?",
    ],
)
def test_general_procedures_and_actions_are_not_classified_as_account_facts(
    query,
):
    assert requires_account_lookup(query) is False


@pytest.mark.parametrize(
    "query",
    [
        "Which subscription plan am I on?",
        "What subscription plan are we currently on?",
        "WHICH SUBSCRIPTION PLAN AM I ON?",
        "Which   subscription   plan   am I on?",
    ],
)
def test_personal_subscription_plan_requires_lookup(query):
    assert requires_account_lookup(query) is True


@pytest.mark.parametrize(
    "query",
    [
        "Which subscription plans are available?",
        "What subscription plan should I choose?",
        "Which subscription plan includes 15 members?",
    ],
)
def test_general_subscription_plan_questions_do_not_require_lookup(query):
    assert requires_account_lookup(query) is False
