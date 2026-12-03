"""Conservative routing for explicit account-specific questions."""

import re

PERSONAL_PAYMENT = re.compile(
    r"\b(?:my|our)\s+"
    r"(?:credit\s+card|debit\s+card|card|payment|invoice|refund|transaction)\b",
    re.IGNORECASE,
)

PAYMENT_FACT = re.compile(
    r"\b(?:charged|debited|deducted|billed|paid|received|arrived|"
    r"processed|pending|declined|failed|status)\b",
    re.IGNORECASE,
)

ACCOUNT_STATE_PATTERNS = (
    re.compile(
        r"\b(?:what|which)\s+(?:subscription\s+)?plan\s+"
        r"(?:am\s+i|are\s+we)\s+(?:currently\s+)?on\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:is|has)\s+(?:my|our)\s+subscription\s+"
        r"(?:been\s+)?(?:active|cancelled|canceled|expired|renewed)\b",
        re.IGNORECASE,
    ),
)


def requires_account_lookup(query: str) -> bool:
    """Route explicit personal facts; never authorize an account lookup."""
    normalized = " ".join(query.split())

    personal_payment_fact = (
        PERSONAL_PAYMENT.search(normalized) is not None
        and PAYMENT_FACT.search(normalized) is not None
    )
    return personal_payment_fact or any(
        pattern.search(normalized) for pattern in ACCOUNT_STATE_PATTERNS
    )
