"""Prepare repeatable, synthetic support scenarios in the development inbox."""

from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID, uuid4

from app import seed
from app.agents.classification_policy import ClassificationContext
from app.agents.classification_schemas import (
    ClassificationRequest,
    ClassificationResult,
    ClassificationRoute,
    EscalationFlag,
)
from app.agents.review_checkpoints import open_review_workflow, setup_review_checkpoints
from app.agents.tool_recovery import ResilientPolicyToolRouter
from app.agents.tool_routing import ToolRoutingContext
from app.audit import record_ticket_transition
from app.config import PROJECT_ROOT, get_settings
from app.database import SessionLocal, engine
from app.models import Ticket
from app.models.enums import TicketCategory, TicketPriority, TicketStatus
from app.retrieval.chunking import chunk_document, sha256_text
from app.retrieval.documents import load_document
from app.retrieval.draft_schemas import DraftParagraph, DraftReady, DraftSource
from app.retrieval.git_source import run_git
from app.retrieval.schemas import (
    Citation,
    RetrievalHit,
    RetrievalQuery,
    RetrievalSuccess,
)
from app.tools.subscription import SyntheticSubscriptionTool
from app.tools.subscription_schemas import SubscriptionLookupSuccess
from app.tools.ticket_history import SyntheticTicketHistoryTool


@dataclass(frozen=True)
class Guide:
    file: str
    section: str
    answer: str

    def fixture_hit(self) -> RetrievalHit:
        path = f"data/knowledge_base/{self.file}"
        commit = (
            run_git(PROJECT_ROOT, "log", "-1", "--format=%H", "--", path)
            .decode()
            .strip()
        )
        document = load_document(
            run_git(PROJECT_ROOT, "show", f"{commit}:{path}"),
            source_path=path,
            source_commit=commit,
        )
        for chunk in chunk_document(document):
            if chunk["section_path"][-1:] == [self.section]:
                return RetrievalHit(
                    text=chunk["chunk_text"],
                    similarity=1.0,
                    citation=Citation.model_validate(
                        {
                            **{
                                key: chunk[key]
                                for key in Citation.model_fields
                                if key in chunk
                            },
                            # This is a demo snapshot with no production ingestion job.
                            "ingestion_run_id": uuid4(),
                            "ingested_at": datetime.now(timezone.utc),
                        }
                    ),
                )
        raise RuntimeError(f"Demo source section is missing: {self.section}")


@dataclass(frozen=True)
class Scenario:
    name: str
    question: str
    route: ClassificationRoute
    category: TicketCategory
    guide: Guide | None = None
    timeout_once: bool = False


SCENARIOS = (
    Scenario(
        "Routine question + approval",
        "How can I invite a teammate to a project?",
        ClassificationRoute.KNOWLEDGE,
        TicketCategory.PRODUCT_GUIDANCE,
        Guide(
            "product-guide.md",
            "Invite teammates",
            "As the workspace owner, go to Settings → Members → Invite member, "
            "enter your teammate's email, choose a role, and send the invitation.",
        ),
    ),
    Scenario(
        "Account lookup",
        "Which subscription plan is my account currently on?",
        ClassificationRoute.ACCOUNT_LOOKUP,
        TicketCategory.BILLING_AND_SUBSCRIPTION,
    ),
    Scenario(
        "Manual escalation",
        "Please process a refund for my latest charge.",
        ClassificationRoute.ESCALATE,
        TicketCategory.BILLING_AND_SUBSCRIPTION,
    ),
    Scenario(
        "Error recovery",
        "My project page keeps loading. What should I try?",
        ClassificationRoute.KNOWLEDGE,
        TicketCategory.TECHNICAL_ISSUES,
        Guide(
            "troubleshooting.md",
            "Project page keeps loading",
            "Copy any unsaved text before refreshing. If the issue persists, "
            "try opening the project in a private browser window.",
        ),
        timeout_once=True,
    ),
)


class DemoRetriever:
    def __init__(self, hit: RetrievalHit | None, *, timeout_once: bool):
        self.hit = hit
        self.timeout_once = timeout_once

    def retrieve(self, query: RetrievalQuery) -> RetrievalSuccess:
        if self.timeout_once:
            self.timeout_once = False
            raise TimeoutError("Simulated demo timeout")
        if self.hit is None:
            raise RuntimeError("No retrieval fixture for this route.")
        return RetrievalSuccess(
            query=query.query,
            profile_id=sha256_text("resolve-ai-demo-retrieval"),
            hits=(self.hit,),
        )


def create_demo_tickets(batch_label: str, actor_id: UUID) -> list[Ticket]:
    with SessionLocal.begin() as session:
        tickets = []
        for scenario in SCENARIOS:
            review_required = scenario.route != ClassificationRoute.ACCOUNT_LOOKUP
            sensitive = scenario.route == ClassificationRoute.ESCALATE
            ticket = Ticket(
                id=uuid4(),
                customer_id=seed.seed_id("profile-alex"),
                assigned_agent_id=actor_id,
                message=f"{batch_label} · {scenario.name} · {scenario.question}",
                category=scenario.category,
                priority=TicketPriority.HIGH if sensitive else TicketPriority.NORMAL,
                status=TicketStatus.AWAITING_REVIEW
                if review_required
                else TicketStatus.OPEN,
                mandatory_escalation=sensitive,
                escalation_reason="Refund requires staff handling."
                if sensitive
                else None,
            )
            session.add(ticket)
            session.flush()
            record_ticket_transition(
                session,
                ticket_id=ticket.id,
                actor_id=actor_id,
                previous=None,
                current=ticket.status,
                version=ticket.version,
            )
            tickets.append(ticket)
        session.flush()
        for ticket in tickets:
            session.expunge(ticket)
    return tickets


def run_demo() -> None:
    if get_settings().app_env != "development":
        raise RuntimeError("The support demo requires APP_ENV=development.")

    guides = [case.guide.fixture_hit() if case.guide else None for case in SCENARIOS]
    seed.main()
    setup_review_checkpoints()
    actor = seed.seed_id("support-agent")
    batch_label = f"Support demo {uuid4().hex[:8]}"
    tickets = create_demo_tickets(batch_label, actor)
    print(f"Search the staff inbox for: {batch_label}", flush=True)

    with open_review_workflow() as workflow:
        for case, ticket, hit in zip(SCENARIOS, tickets, guides, strict=True):
            router = ResilientPolicyToolRouter(
                retriever=DemoRetriever(hit, timeout_once=case.timeout_once),
                subscription=SyntheticSubscriptionTool(engine),
                history=SyntheticTicketHistoryTool(engine),
            )
            result = router.execute(
                ClassificationRequest(message=case.question),
                ClassificationResult(
                    category=case.category,
                    priority=ticket.priority,
                    route_suggestion=case.route,
                    escalation_flags=(
                        (EscalationFlag.REFUND_ACTION,)
                        if ticket.mandatory_escalation
                        else ()
                    ),
                    rationale="Scripted classification for the synthetic support demo.",
                ),
                ToolRoutingContext(
                    authenticated_user_id=actor,
                    ticket_id=ticket.id,
                    expected_customer_id=ticket.customer_id,
                    policy=ClassificationContext(
                        existing_mandatory_escalation=ticket.mandatory_escalation,
                        required_flags=(),
                    ),
                ),
            )
            print(f"{case.name}: {ticket.id} · {result.outcome.status}", flush=True)
            if case.route == ClassificationRoute.ESCALATE:
                if result.outcome.status != "handoff_required" or result.attempts_used:
                    raise RuntimeError(
                        "Expected a manual handoff before any tool call."
                    )
                workflow.start(
                    actor_id=actor,
                    ticket_id=ticket.id,
                    ticket_version=ticket.version,
                    kind="refund",
                )
                print("  Pending manual escalation. Choose Escalate in Human review.")
                continue

            if result.outcome.status != "tools_completed":
                raise RuntimeError(
                    f"Demo route did not complete: {result.outcome.reason}"
                )
            if case.guide:
                retrieved = result.outcome.retrieval
                if not isinstance(retrieved, RetrievalSuccess):
                    raise RuntimeError("Expected a cited retrieval result.")
                if case.timeout_once:
                    if result.attempts_used != 2 or [
                        error.code for error in result.errors
                    ] != ["dependency_timeout"]:
                        raise RuntimeError(
                            "Expected one timeout followed by successful retry."
                        )
                    print("  Attempt 1 timed out. Attempt 2 succeeded.")
                evidence = retrieved.hits[0]
                workflow.start(
                    actor_id=actor,
                    ticket_id=ticket.id,
                    ticket_version=ticket.version,
                    kind="response",
                    draft=DraftReady(
                        paragraphs=(
                            DraftParagraph(text=case.guide.answer, source_ids=("S1",)),
                        ),
                        sources=(
                            DraftSource(
                                source_id="S1",
                                quote=evidence.text,
                                citation=evidence.citation,
                            ),
                        ),
                    ),
                )
                print("  Cited draft waiting for human review.")
            else:
                lookup = result.outcome.subscription
                if not isinstance(lookup, SubscriptionLookupSuccess):
                    raise RuntimeError(
                        "Expected an authorized synthetic subscription lookup."
                    )
                print(
                    f"  Synthetic plan: {lookup.subscription.plan_code} ({lookup.subscription.status})."
                )


if __name__ == "__main__":
    try:
        run_demo()
    finally:
        engine.dispose()
