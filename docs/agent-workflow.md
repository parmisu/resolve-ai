# ResolveAI agent workflow contract

Contract version: 1.0
Status: design specification; not an implemented workflow.

## Purpose and boundaries

Process a ticket into either a source-grounded draft for human approval
or a clearly identified human handoff.

The initial graph does not send customer messages, execute refunds,
change subscriptions, modify account ownership, resolve tickets, or
close tickets.

An approved draft is eligible for a future delivery service. Approval
does not mean delivery or resolution has occurred.

Existing retrieval, guardrail, and draft services remain the source of
truth for their typed results. Do not duplicate evidence assessment in
multiple graph nodes.

## State and runtime context

Use a typed internal state with explicitly validated node updates.
Python type annotations alone do not validate runtime data.

Store JSON-compatible values in checkpoints. Reconstruct existing
Pydantic result models through explicit serialization adapters.
Computed fields such as citation source URLs must not be blindly fed
back into models that forbid extra fields.

### Immutable execution input

| Field | Type | Meaning |
|---|---|---|
| state_schema_version | Literal[1] | Checkpoint schema version |
| workflow_version | Literal["1.0"] | Routing contract version |
| run_id | UUID | Unique processing run |
| thread_id | str | Server-generated checkpoint thread identifier |
| ticket_id | UUID | Ticket to process |
| message_revision | int >= 1 | Ticket version whose message is being processed |
| message_sha256 | SHA-256 string | Hash of the input message |
| customer_id | UUID | Loaded from the authorized ticket record |
| question | str, 1–2000 characters | Validated retrieval question |
| started_at | UTC datetime | Run creation time |

Question text must come from the authorized ticket snapshot or a
validated transformation of it. Do not silently truncate oversized
messages; route them to human review.

Client input and model output cannot supply authoritative customer IDs,
roles, ownership, approval identity, or database status.

### Mutable graph state

| Field | Type | Update rule |
|---|---|---|
| phase | WorkflowPhase | Only through declared transitions |
| expected_ticket_version | int >= 1 | Update after each successful application-owned ticket write |
| classification | ClassificationResult or None | Validated advisory classification |
| route | Route or None | Assigned by deterministic policy |
| retrieval | RetrievalResult or None | Existing typed retrieval result |
| draft_result | DraftResult or None | Existing draft-service result |
| review_item | ReviewItem or None | Exact persisted item presented to staff |
| approval | ApprovalDecision or None | Authenticated human decision |
| failure | WorkflowFailure or None | Structured failure without raw secrets |
| node_executions | int >= 0 | Increment before each node execution |
| model_calls | int >= 0 | Count actual inference requests, including nested calls |
| tool_attempts | int >= 0 | Count external tool attempts |
| retry_counts | map[str, int] | Persisted per-operation retry counters |
| execution_segment | int >= 1 | Increment on an authorized human resume |
| segment_deadline_at | UTC datetime | Deadline for the current active segment |

WorkflowPhase:
- running
- awaiting_human
- approved_for_delivery
- handed_off
- failed
- superseded

Route:
- knowledge
- clarify
- account_lookup
- escalate

ClassificationResult:
- category: existing TicketCategory
- priority: existing TicketPriority
- route_suggestion: Route
- rationale: bounded, non-sensitive summary; no hidden reasoning trace

Classification is advisory. The application owns final routing.

ReviewItem:
- review_id: UUID
- kind: draft | clarification | unsupported | account_lookup | escalation
- content_sha256: SHA-256 over the complete review payload
- ticket_id, run_id, message_revision, expected_ticket_version
- draft and its complete cited evidence, or a fixed handoff message
- created_at and expires_at
- status: pending | approved | rejected | handed_off | expired | superseded

ApprovalDecision:
- review_id
- action: approve | reject | handoff
- reviewer_user_id
- reviewed_content_sha256
- expected_ticket_version
- decision_id: server-generated unique identifier
- decided_at

WorkflowFailure:
- code: FailureCode
- node: node name
- retryable: bool
- safe_message: bounded text without stack traces or credentials
- occurred_at
- correlation_id

### Runtime-only dependencies

Pass the database/session factory, HTTP clients, model adapters,
authorization services, clock, and cancellation controls through runtime
context. Never store them in checkpoint state.

Do not checkpoint bearer tokens, database passwords, raw authentication
headers, or arbitrary tool exception bodies.

State contains customer content and must receive the same access control
and retention treatment as tickets. Raw sensitive content is excluded
from logs and review previews.

### Update and reducer rules

The first implementation is sequential, with one writer per state field.
Use replacement semantics for result fields.

Do not append duplicate evidence or messages through generic list reducers.
Store audit events separately with unique event IDs and idempotency keys.

Clear downstream artifacts when input changes. Never retain an approval
after replacing its question, evidence, or draft.

## Nodes

| Node | Responsibility | Allowed output |
|---|---|---|
| load_ticket | Authenticate, authorize, load ticket, validate input and acquire run ownership | Validated ticket snapshot or boundary rejection |
| classify | Produce validated advisory category, priority and route suggestion | ClassificationResult |
| route_policy | Apply application routing rules | Route |
| retrieve | Call RetrievalTool once with bounded validated input | RetrievalResult |
| prepare_response | Call existing prepare_draft once | DraftReady, GuardrailOutcome or DraftFailure |
| prepare_handoff | Create a fixed, truthful staff-review item | ReviewItem without invented account facts |
| queue_review | Persist review item and associated ticket transition idempotently | Review ID and updated ticket version |
| human_review | Interrupt for an authenticated staff decision | ApprovalDecision or continued pause |
| finalize_review | Revalidate authority, versions, review expiry and payload hash | Approved-for-delivery or handed-off outcome |
| record_failure | Record a bounded failure and stop processing | Failed or superseded outcome |

prepare_response reuses the existing service, which performs evidence
assessment, generation and automated review. Do not run guard_retrieval
again in a preceding node.

The initial graph has no account-lookup implementation. Account-specific
questions are handed to staff; they must not be answered from public
documentation alone.

## Transition conditions

| From | Condition | To |
|---|---|---|
| START | New authorized processing request | load_ticket |
| load_ticket | Eligible ticket and valid snapshot | classify |
| classify | Valid structured result | route_policy |
| route_policy | Mandatory escalation or security-sensitive request | prepare_handoff |
| route_policy | Explicit account facts required | prepare_handoff |
| route_policy | Clarification needed | prepare_handoff |
| route_policy | General knowledge question | retrieve |
| retrieve | ok or empty | prepare_response |
| retrieve | unavailable | Retry only if transient and within budget; otherwise record_failure |
| prepare_response | draft_ready | queue_review |
| prepare_response | abstained | prepare_handoff |
| prepare_response | unavailable or draft_unavailable | record_failure |
| prepare_handoff | Valid review payload created | queue_review |
| queue_review | Review persistence confirmed | human_review |
| human_review | No valid decision | Remain interrupted |
| human_review | Valid decision received | finalize_review |
| finalize_review | Approve a current, unexpired draft | END: approved_for_delivery |
| finalize_review | Reject draft or hand off case | END: handed_off |
| finalize_review | Stale message, review payload or ticket version | record_failure: superseded |
| Any executing node | Deadline or execution budget exhausted | record_failure |
| Any executing node | Non-retryable dependency or validation failure | record_failure |
| record_failure | Failure recording completed or bounded fallback used | END |

Deterministic safety rules take precedence over model suggestions.
See the [escalation and evidence policy](escalation-policy.md) for case rules.
At minimum, existing mandatory_escalation flags and explicit requests
for refunds, account changes, or security intervention cannot be routed
to autonomous action.

Classification must not clear an existing escalation requirement.
Unknown or invalid route values fail closed.

An empty retrieval result is a valid business outcome, not a tool failure.
It follows existing guardrails to a truthful unsupported-review item.

A draft rejected by automated review is never silently approved or
automatically regenerated in a loop.

## Ticket status mapping

Graph phases and TicketStatus are distinct.

| Event | Ticket status effect |
|---|---|
| Authorized claim of an open ticket | open -> processing |
| Persist ordinary draft, clarification or unsupported review item | processing -> awaiting_review |
| Persist mandatory escalation or account-lookup handoff | processing -> escalated |
| Human approves a draft | Remains awaiting_review; approval is stored separately |
| Human rejects or hands off an ordinary draft | awaiting_review -> escalated |
| Execution fails after ownership was acquired | processing -> failed, when a valid conditional write is possible |
| Stale input or concurrent ticket update | Do not overwrite the newer ticket |
| Future confirmed clarification delivery | May enter waiting_on_customer through a separately specified service |
| Future confirmed resolution | May enter resolved through an authorized workflow |
| Authorized staff closure | Existing resolved -> closed API behavior |

A failed run can exist while the ticket still says processing if the
database is unavailable. Report this discrepancy; do not claim that the
ticket update succeeded. Recovery must reconcile it before another run.

Unauthorized and invalid start requests are rejected before creating
workflow state or changing ticket status.

Reprocessing failed, escalated, or waiting-on-customer tickets requires
an explicit authorized application action and a fresh input snapshot.

## Human approval and persistence

The internal `ReviewWorkflow` implements the review boundary for a prepared
`DraftReady` response or a refund, account change, or security handoff. Initialize
or upgrade the checkpoint schema after installing the locked dependencies and
applying the application migrations:

```bash
python -m app.agents.review_checkpoints
```

The setup command uses the configured PostgreSQL database and a dedicated
`resolve_ai_checkpoints` schema. It also creates the `review_operations` journal
for existing installations. Keep the checkpoint schema across restarts and apply
the same access and retention rules to the journal and checkpoints.

Open the service with `open_review_workflow()`. From trusted application code,
pass the authenticated staff user ID, ticket ID, and version used to prepare
the proposal to `start()`. It saves the proposal and returns `pending`. The
returned item carries a run ID, expiry, and content hash. Staff can inspect it
with `get()` from a fresh service instance and submit a `ReviewDecision` to
`resume()` with the run ID and the reviewed hash.

The service checks the current staff role, ticket assignment, and ticket version
before accepting a decision. A support agent reviews assigned tickets.
Administrators can review across the queue and manage ticket assignment. Its ticket lock serializes competing decisions. The proposal
expires after 24 hours. A final checkpoint stores the decision, authenticated
reviewer ID, and server decision timestamp. Replaying the same accepted
decision returns that checkpoint with its original timestamp. Older
checkpoints may have an unknown decision timestamp.

A response approval may include an edited draft using the proposal's cited
sources. The original proposal stays available for comparison. Read
`approved_draft` for the approved response, which uses the edit when supplied.
Consequential proposals accept rejection or staff handoff. Checkpoint contents
include draft text and citations, so database access and retention must follow
ticket data policy.

### Restart recovery

New reviews reuse a run ID for the same ticket and ticket version. Retry
`start()` with the same proposal if the caller lost the run ID. A different
proposal for that version conflicts with the stored request. Older reviews
with random run IDs remain readable and resumable by their existing IDs.

For a known run ID, call `recover()` with the authenticated actor and ticket
ID. The service uses the persisted start record to initialize a missing
checkpoint, runs scheduled graph work, or returns an existing outcome. A
pause awaiting human input stays pending until a decision is accepted.

The decision receipt and append-only audit event commit in the same transaction
before resuming LangGraph. The audit event tracks the action and reviewer
metadata. Draft and evidence content stay in the protected review state.
If processing stops before completion, recovery uses the stored decision,
reviewer ID, and timestamp. A conflicting decision is rejected, and an exact
replay returns the existing result. The original reviewer must still have
access to recover an unfinished decision, and each recovery checks the
current ticket version. The ticket lock serializes these operations across
processes.

The runtime described below covers additional workflow integration, including
ticket status changes, queue persistence, authenticated API entry points, and
delivery. The implemented review service operates on checkpoint state.


Use a persistent checkpointer for resumable execution. An in-memory
checkpointer is acceptable only for isolated tests.

Generate thread IDs on the server and associate them with run and ticket
records. Possession of a thread ID does not grant permission to read or
resume a workflow.

queue_review runs before human_review. It uses an idempotency key derived
from run_id and the review payload hash, with a database uniqueness
constraint. Re-execution returns the existing review item.

human_review performs no non-idempotent writes before interrupt().
Do not swallow the framework interrupt in a broad exception handler.

A resume request is authenticated and authorized before it reaches the
graph. Recheck current staff permissions at finalization.

An active support agent may approve drafts for assigned tickets.
An active administrator may approve drafts across the ticket queue.

Approve only a draft review item. Clarification, unsupported, account
lookup and escalation items are handed to staff in this initial version.

Approval binds to the exact ticket version, message revision, draft,
citations and source excerpts. Editing any of them invalidates approval
and requires a new review item.

Repeated decision_id submissions return the previously recorded result.
Competing decisions are resolved through conditional database updates.

Checkpoint writes and application database writes must not be assumed
to share a transaction. Use idempotent operations and reconciliation.
Never resume a stale checkpoint over a newer ticket or review state.

## Initial execution limits

These are proposed application defaults, not currently enforced settings.

| Limit | Initial value |
|---|---:|
| Retrieval question | 1–2000 characters |
| Retrieval top_k | 3 |
| Minimum cosine similarity | 0.5 |
| Retrieval attempts | 2 total, including initial attempt |
| Successful retrieval snapshots per run | 1 |
| Initial draft generations | 1 |
| Automated draft reviews | 1 |
| Model inference calls per run | 12 |
| External tool attempts per run | 6 |
| Executed graph nodes per run, including resume executions | 24 |
| LangGraph recursion_limit per invocation | 32 |
| Classification request timeout | 120 seconds |
| Embedding request timeout | 120 seconds |
| Assessment, generation or review request timeout | 180 seconds |
| Active execution segment deadline | 1200 seconds |
| Transient read-operation retry | At most 1 retry per operation |
| Retry delay | 1 second, only when budget remains |
| Human review expiry | 24 hours |

Top_k=3 is an initial choice informed by the small development baseline,
not a general quality guarantee. Retrieved hits still require assessment.

Count nested assessor calls individually. A graph-node count is not a
model-call count. Budget checks occur before every external attempt.

The deadline covers the entire active segment, including nested calls,
retries and backoff. Per-request timeouts alone are insufficient.

Clamp each request timeout to the remaining segment budget. The execution
wrapper must also enforce the segment deadline and cancellation.

Waiting for a human does not consume active execution time. A valid
resume gets a fresh segment deadline, while cumulative call, retry and
node budgets remain unchanged.

LangGraph recursion_limit is an additional framework limit, not the
application node counter or a wall-clock deadline.

Existing services currently use fixed request timeouts and do not expose
a shared call budget. Budget-aware adapters and deadline propagation are
implementation prerequisites.

## Failure states and retry policy

| FailureCode | Retry? | Behavior |
|---|---|---|
| invalid_input | No | Reject start or require human handling |
| access_denied | No | Reject without leaking ticket contents |
| stale_ticket | No | Supersede run; preserve current ticket |
| invalid_classification | No | Stop and record failure |
| dependency_timeout | Bounded, read-only operations only | Retry if safe and budget remains |
| dependency_unavailable | Bounded, read-only operations only | Otherwise stop |
| index_not_ready | No automatic retry | Repair/index corpus before a new run |
| invalid_index_metadata | No | Stop; evidence cannot be trusted |
| assessment_unavailable | No automatic retry initially | Stop without claiming support |
| invalid_evidence | No | Stop without exposing candidate evidence as approved |
| generation_failed | No automatic retry initially | Stop without exposing unapproved text |
| candidate_mismatch | No | Reject draft/source mismatch |
| review_failed | No automatic retry initially | Stop without approval |
| review_rejected | No | Stop; preserve safe diagnostic metadata |
| budget_exceeded | No | Stop additional work |
| deadline_exceeded | No | Cancel active work and stop |
| checkpoint_failure | No blind replay | Reconcile persisted state first |
| persistence_failure | No blind replay | Reconcile writes and run ownership |
| approval_expired | No | Mark review expired; require fresh processing |
| approval_mismatch | No | Reject decision; preserve pending review |
| internal_error | No | Record correlation ID and stop safely |

Retry eligibility is determined by application exception classification,
not by model output.

If an existing service exposes only a broad unavailable reason and loses
the transient/non-transient distinction, default to no automatic retry
until its adapter can classify the failure reliably.

Transport retries, graph retries and service retries share one budget.
Do not stack independent retry mechanisms.

When record_failure cannot write to the database, emit a redacted
operational error with run_id and correlation_id and terminate. Do not
recursively invoke record_failure.

## Required implementation tests

- Valid knowledge question reaches a human-review checkpoint.
- Empty retrieval produces an unsupported-review item.
- Dependency failure is distinct from empty evidence.
- Security and account-specific routing cannot be overridden by the model.
- Actual nested model calls consume the shared budget.
- Deadline and retry limits stop additional calls.
- Invalid draft references and rejected automated reviews never yield approval.
- Unauthorized, expired and mismatched approval attempts are rejected.
- Duplicate resume and queue operations do not create duplicate effects.
- Message edits or concurrent ticket changes invalidate stale work.
- Checkpoint recovery preserves counters and input identity.
- Persistent failure does not falsely report a successful ticket update.
- Graph completion never implies that a customer message was delivered.

## Implementation sequence

1. Typed state and runtime validation.
2. Deterministic routing and transition tests.
3. Budget-aware adapters around existing retrieval and drafting services.
4. LangGraph assembly with fake dependencies and an in-memory test checkpointer.
5. Persistent checkpoints, review storage and idempotent resume handling.
6. Authorized API integration and recovery tests.
7. Separately designed delivery and resolution workflows.

Do not enable production approval/resume flows before the persistence,
authorization and stale-version tests pass.

## References

- https://docs.langchain.com/oss/python/langgraph/graph-api
- https://docs.langchain.com/oss/python/langgraph/interrupts
- https://docs.langchain.com/oss/python/langgraph/persistence