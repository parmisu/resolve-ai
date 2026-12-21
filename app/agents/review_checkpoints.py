"""PostgreSQL storage for LangGraph review checkpoints."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager

from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.conninfo import make_conninfo
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session

from app.agents.review_journal import ReviewJournal
from app.agents.review_workflow import ReviewWorkflow
from app.config import get_settings
from app.database import SessionLocal

CHECKPOINT_SCHEMA = "resolve_ai_checkpoints"


def _connection_string(url: URL) -> str:
    return make_conninfo(
        url.set(drivername="postgresql").render_as_string(hide_password=False),
        options=f"-c search_path={CHECKPOINT_SCHEMA}",
        connect_timeout=5,
    )


def setup_review_checkpoints(url: URL | None = None) -> None:
    """Initialize the separate checkpoint schema before running the workflow."""
    connection_string = _connection_string(url or get_settings().database_url)
    with PostgresSaver.from_conn_string(connection_string) as saver:
        saver.conn.execute(f"CREATE SCHEMA IF NOT EXISTS {CHECKPOINT_SCHEMA}")
        saver.setup()
        ReviewJournal(saver.conn).setup()


@contextmanager
def open_review_workflow(
    *, session_factory: Callable[[], Session] = SessionLocal
) -> Iterator[ReviewWorkflow]:
    """Open a short-lived workflow service using the application database."""
    connection_string = _connection_string(get_settings().database_url)
    with PostgresSaver.from_conn_string(connection_string) as saver:
        yield ReviewWorkflow(
            saver, journal=ReviewJournal(saver.conn), session_factory=session_factory
        )


if __name__ == "__main__":
    setup_review_checkpoints()
