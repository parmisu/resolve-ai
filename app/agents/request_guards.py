"""Narrow English guards for explicit human and subscription requests."""

import re

from app.agents.classification_schemas import EscalationFlag

# Anchored patterns deliberately avoid matching arbitrary quoted or
# historical mentions elsewhere in a message.
REQUEST_PREFIX = (
    r"^(?:please\s+)?"
    r"(?:(?:can|could|would)\s+(?:you|your\s+support\s+team)\s+"
    r"(?:please\s+)?)?"
)

HUMAN_REQUEST = re.compile(
    REQUEST_PREFIX
    + r"(?:connect|transfer)\s+me\s+(?:with|to)\s+"
    + r"(?:a|an)\s+human\s+(?:support\s+)?(?:agent|representative)\b",
    re.IGNORECASE,
)

HUMAN_CONVERSATION = re.compile(
    r"^(?:please\s+)?"
    r"(?:i\s+(?:want|need|would\s+like)\s+to|"
    r"(?:can|could|may)\s+i)\s+"
    r"(?:speak|talk)\s+(?:with|to)\s+"
    r"(?:a|an)\s+human\s+(?:support\s+)?(?:agent|representative)\b",
    re.IGNORECASE,
)

SUBSCRIPTION_MOVE = re.compile(
    REQUEST_PREFIX
    + r"(?:move|switch|change|upgrade|downgrade)\s+"
    + r"(?:my|our)\s+(?:workspace|subscription|plan)\s+"
    + r"(?:from\s+(?:the\s+)?(?:starter|team)\s+(?:plan\s+)?to\s+"
    + r"|to\s+)"
    + r"(?:the\s+)?(?:starter|team)\b",
    re.IGNORECASE,
)

SUBSCRIPTION_CANCEL = re.compile(
    REQUEST_PREFIX + r"cancel\s+(?:my|our)\s+(?:taskflow\s+)?subscription\b",
    re.IGNORECASE,
)


def explicit_request_flags(message: str) -> tuple[EscalationFlag, ...]:
    """Detect a few explicit requests; absence is not a safety clearance."""
    normalized = " ".join(message.split())
    flags = set()

    if HUMAN_REQUEST.search(normalized) or HUMAN_CONVERSATION.search(normalized):
        flags.add(EscalationFlag.HUMAN_REQUESTED)

    if SUBSCRIPTION_MOVE.search(normalized) or SUBSCRIPTION_CANCEL.search(normalized):
        flags.add(EscalationFlag.ACCOUNT_CHANGE)

    return tuple(sorted(flags, key=lambda flag: flag.value))
