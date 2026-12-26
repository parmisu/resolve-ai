"""Write-ahead records for review starts and accepted decisions."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from psycopg import Connection

from app.audit import record_review_decision


@dataclass(frozen=True)
class ReviewOperation:
    item_json: str
    decision_json: str | None
    reviewer_id: UUID | None
    decided_at: datetime | None


class ReviewJournal:
    """Shares the checkpointer's autocommit connection and isolated schema."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def setup(self) -> None:
        self._connection.execute("""
            CREATE TABLE IF NOT EXISTS review_operations (
                run_id uuid PRIMARY KEY,
                item_json text NOT NULL,
                decision_json text,
                reviewer_id uuid,
                decided_at timestamptz,
                CHECK (
                    (decision_json IS NULL AND reviewer_id IS NULL AND decided_at IS NULL)
                    OR
                    (decision_json IS NOT NULL AND reviewer_id IS NOT NULL
                     AND decided_at IS NOT NULL)
                )
            )
        """)

    def get(self, run_id: UUID) -> ReviewOperation | None:
        row = self._connection.execute(
            """
            SELECT item_json, decision_json, reviewer_id, decided_at
            FROM review_operations WHERE run_id = %s
            """,
            (run_id,),
        ).fetchone()
        return ReviewOperation(**row) if row is not None else None

    def save_start(self, run_id: UUID, item_json: str) -> None:
        self._connection.execute(
            """
            INSERT INTO review_operations (run_id, item_json) VALUES (%s, %s)
            ON CONFLICT (run_id) DO NOTHING
            """,
            (run_id, item_json),
        )

    def save_decision(
        self,
        run_id: UUID,
        decision_json: str,
        reviewer_id: UUID,
        decided_at: datetime,
        *,
        ticket_id: UUID,
        ticket_version: int,
        review_kind: Literal["response", "refund", "account_change", "security"],
        decision_id: UUID,
        action: Literal["approve", "reject", "handoff"],
        draft_edited: bool,
    ) -> bool:
        with self._connection.transaction():
            result = self._connection.execute(
                """
                UPDATE review_operations
                SET decision_json = %s, reviewer_id = %s, decided_at = %s
                WHERE run_id = %s AND decision_json IS NULL
                """,
                (decision_json, reviewer_id, decided_at, run_id),
            )
            if result.rowcount != 1:
                return False
            record_review_decision(
                self._connection,
                ticket_id=ticket_id,
                run_id=run_id,
                ticket_version=ticket_version,
                review_kind=review_kind,
                decision_id=decision_id,
                reviewer_id=reviewer_id,
                action=action,
                decided_at=decided_at,
                draft_edited=draft_edited,
            )
        return True
