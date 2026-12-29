# ResolveAI

An agentic AI customer support platform for a fictional SaaS company.

## Development status

Initial project structure and Python tooling are configured.
Application features are under development.

## Local setup

The initial dependency lock was generated on macOS with Python 3.11.17.

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes -r requirements-lock.txt
```

## Code quality

```bash
python -m pip check
python -m ruff check .
python -m ruff format --check .
```

To apply formatting:

```bash
python -m ruff format .
```

## Update the dependency lock

After changing dependencies in pyproject.toml:

```bash
python -m piptools compile --extra dev --generate-hashes --output-file requirements-lock.txt pyproject.toml
```

## Tests

Test directories are prepared. Automated tests will be added alongside implementation.

## Local database setup

Prerequisites: Python 3.11+, Docker Desktop with Docker Compose, and a
running Docker engine.

Run these commands from the repository root.

### Configure the environment

Create `.env` from `.env.example` if it does not already exist:

```bash
cp -n .env.example .env
```

Set a local development password in `.env`. Never commit this file.

The application connects to PostgreSQL at `127.0.0.1:5433`.
Docker maps this port to PostgreSQL's internal port `5432`.

### Install dependencies

With the Python virtual environment activated:

```bash
python -m pip install --require-hashes -r requirements-lock.txt
```

### Start PostgreSQL and apply migrations

```bash
docker compose up -d --wait db
python -m alembic upgrade head
python -m alembic current
python -m alembic check
```

### Load synthetic demo data

Set `APP_ENV=development` in `.env`, then run:

```bash
python -m app.seed
```

The seed creates four users, two customers, two subscriptions, and three
tickets. Repeated runs skip existing demo records without overwriting them.

All seed data is fictional. Subscription dates are fixed for reproducibility.
Seeded users are database fixtures; they do not provide a login mechanism.

For a five-step walkthrough with visible Inbox tickets, see the
[ResolveAI support demo](docs/support-demo.md).

### Run checks

```bash
python -m pytest -q
python -m ruff check .
python -m ruff format --check .
```

### Stop PostgreSQL

```bash
docker compose stop db
```

Database data is retained in the Docker volume.

## Ticket API

Start the database, then run the API from the repository root with the
virtual environment activated:

```bash
docker compose up -d --wait db
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Interactive documentation: http://127.0.0.1:8000/docs

### Development authentication

Ticket endpoints require a Bearer token. With `APP_ENV=development`,
configure `DEV_API_TOKENS` in `.env` as a JSON mapping from a seeded user's
`auth_subject` to a unique, randomly generated token.

Generate a token locally:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Configuration structure; replace each placeholder with a different token:

```dotenv
DEV_API_TOKENS='{"synthetic:customer-alex":"REPLACE_WITH_RANDOM_TOKEN","synthetic:customer-sam":"REPLACE_WITH_ANOTHER_RANDOM_TOKEN","synthetic:support-agent":"REPLACE_WITH_ANOTHER_RANDOM_TOKEN","synthetic:administrator":"REPLACE_WITH_ANOTHER_RANDOM_TOKEN"}'
```

Restart the API after changing `.env`. In Swagger's **Authorize** dialog,
paste only the token into **Value**. Authentication may need to be repeated
after refreshing the page.

These tokens are for local development only. Never commit real tokens.
Authentication for public deployment is not yet implemented; protected
endpoints reject requests outside the development environment.

### Staff ticket inbox

With the API running, open [Ticket inbox](http://127.0.0.1:8000/inbox)
and enter the development token for a support agent or administrator.
Support agents see their assigned tickets. Administrators see the full queue.
The browser keeps the token in memory until you disconnect or reload the page.

Search by message text or ticket ID prefix. Combine search with status, priority,
and category filters, or open the **Awaiting review**, **Escalated**, and
**Urgent** views. Results are ordered newest first. Select a ticket to read its
message, classification, current workflow status, and recent timeline. Close
the details to return to the same page. To enable review status for local
development, initialize the review checkpoint storage once:

```bash
python -m app.agents.review_checkpoints
```

Open **AI evidence** in the ticket details to see the cited policy passages for
the current ticket version and recorded workflow steps, tool attempts, and
safe error codes across recent ticket runs. Source links point to the cited
Git commit. A ticket with no recorded sources or tool activity shows an
empty state.

For a ticket with a pending review, open **Human review** to approve the
original draft, edit and approve, reject, or escalate for staff handling.
The editor preserves the original draft for comparison. Approvals record
**Approved for delivery**. Escalation records **Handed off**. The panel shows
the reviewer and timestamp for a recorded decision.

#### Ticket analytics

Open **Ticket analytics** above the inbox filters to see total tickets and
the status mix for all tickets visible to your staff account. These counts use
the same access rules as the inbox.

Customer delivery is not tracked yet. The dashboard shows time from ticket
creation to its first recorded draft approval as a separate metric, averaged
across tickets with an approval. Suggestion acceptance is the share of
recorded response-draft decisions approved as written or after editing.
Rejected and escalated response drafts count toward the denominator.
Pending reviews, non-response cases, and older decisions without a recorded
review type are excluded.

#### Inbox API configuration

The inbox uses the origin that served the page by default. Set
`INBOX_API_BASE_URL` on the server that serves the inbox to use a same-origin
proxy prefix such as `/gateway` or a separate API such as
`https://api.example.com`. HTTP is supported for local loopback testing.
The prefix should route to the API root, before `/tickets`.

For a separate API origin, set `INBOX_ALLOWED_ORIGINS` on the API server to a
JSON list of the frontend origins allowed to make requests. For example,
`INBOX_ALLOWED_ORIGINS='["http://127.0.0.1:8001"]'` allows that local inbox.
Restart the configured servers and reload the inbox after making changes.
With the default settings, the inbox runs on the same origin.

### Endpoints

| Method | Path | Behavior |
|---|---|---|
| POST | `/tickets` | Create a ticket for the authenticated customer |
| GET | `/tickets` | List accessible tickets with filters and pagination |
| GET | `/tickets/{ticket_id}` | Retrieve an accessible ticket |
| PATCH | `/tickets/{ticket_id}` | Update permitted fields using the current version |
| POST | `/tickets/{ticket_id}/close` | Allow authorized staff to close a resolved ticket |
| PUT | `/tickets/{ticket_id}/assignment` | Assign or unassign a reviewer as an administrator |

List filters: `status`, `category`, and `priority`.
Pagination: `limit` (1–100, default 20) and `offset` (default 0).

| Role | Ticket scope | Permissions |
|---|---|---|
| `customer` | Own tickets | Create tickets and edit the message on open tickets |
| `support_agent` (reviewer) | Assigned tickets | Review drafts, update priority on editable tickets, and close resolved tickets |
| `administrator` | All tickets | Staff operations and reviewer assignment |

Assignment takes the current ticket `version` and `assigned_agent_id`.
Choose an active support agent or use `null` to unassign. New tickets
enter the administrator's queue until assigned. Use the current
`version` for update, assignment, and close requests. Stale versions
return `409 Conflict`. Assignment returns the ticket ID, assignee ID, and
version. Other ticket responses use the public ticket schema.

### API tests

Create the dedicated test database once:

```bash
docker compose exec db createdb -U resolve_ai resolve_ai_test
```

If it already exists, continue with migrations:

```bash
POSTGRES_DB=resolve_ai_test python -m alembic upgrade head
python -m pytest -q
```

Integration tests require PostgreSQL to be running. They use synthetic
fixtures and test-only tokens, and roll back database changes after each
test. Uvicorn does not need to be running.

### Troubleshooting

- `401`: authorize with a valid token for an active user.
- `403`: the authenticated user cannot perform the requested action.
- `404`: the ticket does not exist or is not accessible to the customer.
- `409`: fetch the latest version and check the ticket's current state.
- `422`: check the request body, UUID, and query parameters.
- PostgreSQL connection refused: start Docker Desktop and the `db` service.

Database outages currently produce a generic `500` response. A dedicated
readiness check and graceful database-unavailable handling remain to be added.

## Knowledge-base ingestion

The ingestion pipeline loads committed Markdown documents from
`data/knowledge_base/`, validates front matter, selects applicable active
versions, and stores section-based chunks in PostgreSQL.

Prerequisites: Git, installed project dependencies, a running database,
and migrations applied.

```bash
docker compose up -d --wait db
python -m alembic upgrade head
python -m app.retrieval.ingest --ref HEAD --as-of 2026-11-28
```

`--ref` accepts a Git branch, tag, or full commit hash.
`--as-of` selects the policy applicability date; if omitted, UTC today is used.

The source snapshot is resolved to a full commit hash before loading.
Uncommitted document edits are not ingested. Commit document changes first
and increment the document version whenever its content changes.

### Chunking and provenance

- Each ATX-heading section becomes one chunk, with no overlap.
- Tables and fenced code blocks remain intact within a section.
- Sections exceeding 6,000 Unicode characters fail ingestion.
- Chunk IDs are deterministic and exclude run IDs and timestamps.
- Metadata retains document identity, version, section, source commit,
  content hashes, and exact character offsets.

See [the metadata contract](docs/retrieval-metadata.md).

### Repeated runs and failures

Re-ingesting identical sources with the same chunking configuration reuses
existing chunk records. Each execution creates a separate ingestion-run
record and updates the reused chunks' latest ingestion metadata.

A successful run publishes a complete active snapshot. Previously active
chunks absent from that snapshot become inactive; their records remain
available for provenance.

Conflicting content under an existing document ID and version is rejected.
An empty eligible selection is rejected to prevent accidental empty-index
publication.

Document and chunk changes are transactional. Processing or storage
failures roll back those changes and preserve the previous active index.
A failed-run report is retained when the database transaction remains usable.

Invalid Git references and unavailable database connections may prevent
creation of a run record. The CLI exits with a nonzero status on failure.

### Validation

Run the complete test suite with PostgreSQL available:

```bash
POSTGRES_DB=resolve_ai_test python -m alembic upgrade head
python -m pytest -q
```

Tests cover document validation, immutable Git snapshots, deterministic
chunking, version selection, repeated indexing, revision replacement,
and rollback after chunking or storage failures.

### Current limitations

This pipeline stores text and metadata; it does not generate embeddings
or perform semantic retrieval.

The initial parser supports ATX headings and fenced code blocks rather
than full CommonMark. Published versions use numeric MAJOR.MINOR.PATCH;
prerelease versions are not supported.

Ingestion replaces the entire TaskFlow knowledge-base snapshot and must
not be used as a partial-document update operation.

### Local embeddings and vector indexing

Knowledge embeddings are generated locally with Ollama using
`nomic-embed-text:v1.5` and stored in PostgreSQL through pgvector.
Each embedding has 768 dimensions.

Prerequisites:
- Docker Desktop and the database service are running.
- Ollama is running with `nomic-embed-text:v1.5` installed.
- Database migrations have been applied.
- Knowledge ingestion has published an active chunk snapshot.

Prepare the model and database:

```bash
ollama pull nomic-embed-text:v1.5
docker compose up -d --wait db
python -m alembic upgrade head
```

If no active chunks exist, ingest the knowledge documents first.
Choose an `--as-of` date appropriate for the documents' effective dates:

```bash
python -m app.retrieval.ingest --ref HEAD --as-of 2026-11-28
```

Generate and persist embeddings:

```bash
python -m app.retrieval.embed_index
```

Optional settings:

```bash
python -m app.retrieval.embed_index \
  --ollama-url http://127.0.0.1:11434 \
  --batch-size 8
```

The command reports the embedding profile, model digest, active chunk
count, and numbers of created and reused embeddings.

Repeated runs reuse embeddings for the same chunk and profile.
The profile includes the model name and digest, dimensions, task
prefixes, normalization recipe, and truncation setting. A changed model
digest produces a different profile; previous embeddings are retained.

Documents use the `search_document: ` prefix; queries use
`search_query: `. Inputs are sent with truncation disabled. Returned
vectors must contain 768 finite numeric values and have nonzero
magnitude; they are then L2-normalized.

Indexing shares the ingestion advisory lock so participating ingestion
and indexing jobs cannot change the active snapshot concurrently.
All newly generated embeddings are committed together. A failure
rolls back new writes from that indexing run.

Do not update or replace the Ollama model while indexing. The client
checks the model digest before and after embedding requests, but these
checks do not make a mutable model tag immutable.

Embeddings are persisted at this stage. Similarity retrieval and its
query interface are implemented separately.

#### Embedding tests

Embedding unit tests mock Ollama responses. Vector indexing integration
tests use deterministic fake embeddings and temporary schemas in
`resolve_ai_test`; they do not require a running Ollama server.

```bash
POSTGRES_DB=resolve_ai_test python -m alembic upgrade head
python -m pytest \
  tests/unit/test_embeddings.py \
  tests/integration/test_vector_index.py -q
```

### Typed knowledge retrieval

`RetrievalTool` searches active knowledge chunks using the query
embedder's profile. It returns evidence and citations, not a generated
customer-facing answer.

Input is validated through `RetrievalQuery`:
- `query`: trimmed text, 1–2,000 characters, containing a letter or number.
- `top_k`: integer from 1 to 10; default 5.
- `min_similarity`: cosine similarity threshold from -1 to 1;
  default 0.5. This is an initial setting, not a calibrated confidence score.

Example:

```python
import httpx

from app.database import engine
from app.retrieval.embeddings import OllamaEmbedder
from app.retrieval.schemas import RetrievalQuery
from app.retrieval.tool import RetrievalTool

try:
    with httpx.Client(
        base_url="http://127.0.0.1:11434",
        timeout=120.0,
        trust_env=False,
    ) as client:
        tool = RetrievalTool(engine, OllamaEmbedder(client))
        result = tool.retrieve(
            RetrievalQuery(
                query="What is included in the TaskFlow Team plan?",
                top_k=3,
            )
        )
        print(result.model_dump_json(indent=2))
finally:
    engine.dispose()
```

Ollama client initialization can raise `EmbeddingError` before the
retrieval tool is constructed; callers should handle this at their
application boundary.

#### Outcomes

- `ok`: eligible evidence was found.
- `empty`: no active documents, no results above the similarity threshold,
  or only heading-only candidates.
- `unavailable`: embedding or database failure, incomplete profile
  coverage, or invalid index metadata.

Invalid requests raise a validation error before query embedding.

Only active chunks with the current embedding profile are eligible.
Missing embeddings for any active chunk return `index_not_ready`
instead of a partial result.

#### Ranking and citations

PostgreSQL computes cosine distances. Candidates meeting the similarity
threshold are ranked using reciprocal rank fusion of semantic ranks and
rarity-weighted lexical matches. Heading-only chunks are excluded.

`similarity` is the original cosine similarity.
`ranking_score` determines the final ordering and is not a confidence
probability. Neither score guarantees that the evidence answers the query.

Citations include document identity, version, section, source commit,
content hashes, offsets, and ingestion provenance. Source URLs point to
immutable Git revisions. Retrieved text and provenance are checked for
consistency before being returned.

The retriever uses the active ingestion snapshot. It does not select
historical policies or independently refresh effective dates.
Re-ingest and index documents when the applicable snapshot changes.

Retrieved content is evidence, not executable instructions, and must
never override application authorization or human-review rules.

#### Retrieval tests

```bash
python -m pytest \
  tests/unit/test_retrieval_schemas.py \
  tests/unit/test_retrieval_ranking.py \
  tests/integration/test_retrieval.py -q
```

Integration tests require PostgreSQL and use synthetic vectors in
temporary schemas within `resolve_ai_test`. They do not require Ollama.

Current limitations:
- All active candidates are loaded and validated per query; this is
  intended for the small initial knowledge base.
- Lexical normalization is a minimal English heuristic.
- Retrieval quality and thresholds still require evaluation against a
  broader labeled question set.
- Agent-framework registration and customer-facing API integration are
  separate follow-up work.

  ### Evidence guardrails and safe abstention

Retrieved passages are candidates, not proof that a question can be
answered. Evidence assessment uses the local Ollama model `llama3.2:3b`
before preparing a review-only outcome.

The assessor returns a structured decision:
- `supported`
- `clarification_required`
- `unsupported`
- `conflicting_evidence`
- `account_lookup_required`
- `human_review_required`

The model selects source IDs and line ranges. Application code validates
these selections and extracts original source text instead of accepting
model-written quotations. Selected sections are returned in full, once
per source, to preserve table headers and surrounding conditions.

For a tentative supported decision, each selected source is assessed
again individually. Sources judged unsupported are removed. If none
remain, the outcome abstains. Review failures do not return tentative
support.

#### Application outcomes

`guard_retrieval` returns:
- `evidence_ready`: verified source excerpts are available for human review.
- `abstained`: a fixed message requests clarification, explains insufficient
  evidence, or identifies the need for account lookup or human review.
- `unavailable`: retrieval, assessment, or evidence validation failed.

All outcomes require human review. This component does not send replies,
perform account lookups, issue refunds, change subscriptions, or create
an escalation. Its messages do not claim those actions occurred.

A narrow English routing heuristic identifies explicit personal payment
and account-state questions before evidence assessment. It indicates
that an authorized lookup is needed; it does not grant access.

#### Tests

The unit tests mock Ollama and verify structured output validation,
source selection, exact extraction, duplicate removal, abstention,
account routing, and failure handling.

```bash
python -m pytest \
  tests/unit/test_evidence_schemas.py \
  tests/unit/test_evidence.py \
  tests/unit/test_guardrails.py \
  tests/unit/test_request_scope.py -q
```

Local smoke testing also checked:
- Team monthly pricing: supported by the complete Available plans section.
- An undocumented lifetime Enterprise plan: unsupported.
- A synthetic personal card charge: account lookup required.

These examples were used during development and are not a held-out
quality benchmark.

#### Limitations

- Model judgments can be wrong. Exact source matching verifies provenance,
  not semantic correctness.
- Source-by-source review uses the same model and is not an independent
  correctness guarantee.
- Each retained source must independently support the question. Questions
  requiring several complementary sources may conservatively abstain.
- A reported conflict confined to one source section fails closed.
- Account routing is a narrow English heuristic, not comprehensive intent
  classification or an authorization mechanism.
- Structured output and prompt instructions do not guarantee resistance
  to prompt injection.
- Input budgets and per-request timeouts are enforced. Source review adds
  model calls and latency; an end-to-end deadline is not yet implemented.
- Broader evaluation must cover paraphrases, unrelated questions, false
  premises, conflicting documents, and adversarial instructions.
- Supported outcomes contain evidence for review, not a generated final
  customer answer.

  ## Evidence-grounded response drafts

ResolveAI can prepare a support response draft from retrieved and assessed
knowledge-base evidence. Drafts remain subject to human approval and are
not automatically sent to customers.

### Draft preparation

The `prepare_draft` service:

1. Applies retrieval and evidence guardrails.
2. Assigns source identifiers to verified evidence.
3. Generates a concise, single-paragraph draft with source references.
4. Reviews the draft against its cited evidence.
5. Returns a draft only when all required review checks pass.

Generated drafts are currently limited to one paragraph of up to 1,200
characters. Each paragraph must reference at least one supplied source.

Source identifiers are mapped to the original citations in application
code. The model does not create source URLs or provenance metadata.
Retained citations include document identity, version, section, chunk
identity, and the immutable Git source reference.

### Outcomes

- `draft_ready`: a reviewed draft with its cited sources.
- `abstained`: evidence guardrails could not support an answer or require
  clarification, account access, or human intervention.
- `unavailable`: retrieval or evidence assessment could not complete.
- `draft_unavailable`: generation failed, the candidate did not match the
  verified inputs, or draft review failed or rejected the response.

Unapproved draft text is not included in failure responses.
All outcomes require human review.

`render_draft` produces a plain-text preview labelled
`DRAFT — HUMAN APPROVAL REQUIRED`, with source identifiers and references.

### Local dependencies

Live draft preparation requires PostgreSQL, indexed knowledge embeddings,
and Ollama with the configured embedding and generation models:

- `nomic-embed-text:v1.5`
- `llama3.2:3b`

Unit tests mock model responses and do not require a running Ollama server.

### Limitations

Automated review is an additional check, not a guarantee of factual
correctness. Generation and review use the same local model and can share
errors. Source references establish provenance but do not by themselves
prove that every claim follows from the evidence.

The current implementation prepares drafts only. Customer delivery,
persistent draft storage, and the human approval workflow are not
implemented by this service.

## Advisory ticket classification

Ticket classification uses local Ollama with `qwen2.5:7b`.

Install the model before running live classification:

```bash
ollama pull qwen2.5:7b
```

The classifier returns a validated Pydantic result containing:

- An existing ticket category.
- A suggested priority: low, normal, high, or urgent.
- A suggested route.
- Explicit escalation flags.
- A bounded rationale for internal review.

Invalid output, inconsistent flags, truncated responses, and dependency
failures produce explicit errors rather than a guessed classification.
The adapter makes one request without automatic retries.

Application policy produces the effective route separately from the model
suggestion. It preserves existing mandatory escalation, combines required
flags, and applies narrow English guards for explicit human-support and
subscription-change requests. Existing account-lookup routing is also
applied.

Trusted classification context must come from authorized application data,
not customer-supplied fields or model output.

This component does not update tickets, execute account changes, create
an escalation record, send replies, or grant authorization.

### Development observations

On six manually authored development cases using the same revised prompt:

- Llama 3.2 3B with the original policy matched 2/6 cases.
- Qwen 2.5 7B with the original policy matched 3/6 cases.
- Qwen 2.5 7B with the additional request guards matched 5/6 cases.

A match requires the expected category, priority, effective route, and
escalation flags. These are small development smoke tests, not held-out
accuracy estimates.

In the final run, application guards corrected missed subscription-change
and human-support requests. The model's raw route suggestions remained
incorrect for those two cases.

The remaining mismatch was a report of suspicious access from the previous
week, classified as urgent instead of high. Security escalation was retained;
the application did not automatically lower the suggested priority.

### Limitations

Pydantic validates structure and declared consistency rules, not semantic
correctness. The model can miss requests, invent escalation reasons, or
overestimate urgency.

Request guards cover a limited set of English expressions. Absence of a
guard match is not evidence that a request is safe or suitable for
autonomous handling. The guards were developed using observed failures.

Rationale remains untrusted model-generated text. Prompt instructions do
not guarantee that it excludes sensitive information; do not automatically
publish it or log it as sanitized content.

Model tags are mutable. These smoke-test results are not a digest-pinned,
repeated evaluation.

The adapter uses a per-request HTTP timeout. Shared workflow budgets and
an end-to-end deadline are not implemented by this component.

The classifier is not yet integrated into the LangGraph runtime or a
customer-facing API. Human oversight remains required.

### Tests

Classification unit tests mock Ollama and do not require a running model:

```bash
python -m pytest \
  tests/unit/test_classification_schemas.py \
  tests/unit/test_classifier.py \
  tests/unit/test_classification_policy.py \
  tests/unit/test_request_guards.py -q
```

## Synthetic subscription lookup

`SyntheticSubscriptionTool` provides read-only subscription facts for
the customer who owns an authorized ticket.

The application supplies `SubscriptionLookupContext` using an authenticated
user ID and a server-selected ticket ID. This context must not come directly
from an LLM or an untrusted request body. UUID validation is not authentication.

### Access rules

- Active customers can read subscription facts through their own tickets.
- Reviewers can look up customers through tickets assigned to them.
- Administrators can use any eligible ticket. Lookups remain tied to its owner.
- The ticket owner must be an active customer.
- Requester and owner identities must use the `synthetic:` subject prefix.
- The tool runs only when `APP_ENV=development`.
- Missing and inaccessible tickets return the same `access_denied` outcome.

The synthetic prefix restricts demo data; it does not establish identity
or replace authentication.

### Returned facts

Successful results contain the stored plan code, subscription status,
billing-period dates, cancellation-at-period-end flag, record update time,
and lookup observation time.

Customer email addresses, authentication subjects, and payment credentials
are not returned.

Stored facts are reported without inferring lifecycle changes from the
current date. In particular, an active subscription with
`cancel_at_period_end=true` is not reported as already cancelled.
`observed_at` records lookup time, not proof that upstream billing data
has been refreshed.

### Typed failures

Failures distinguish invalid requests, disallowed environments, denied
access, missing subscriptions, database timeouts, database failures,
and invalid subscription data.

A missing subscription does not imply a default plan or cancellation.
Database errors do not expose SQL statements or underlying exception text.

### Read-only execution and limits

Each lookup uses a PostgreSQL read-only transaction with a five-second
statement timeout and a two-second lock timeout. These limits do not
constitute a complete end-to-end request deadline.

The tool does not change subscriptions, issue refunds, cancel accounts,
or update tickets. API and LangGraph integration are separate work.

Run the tests with PostgreSQL available:

```bash
python -m pytest tests/integration/test_subscription_tool.py -q

## Synthetic ticket history

`SyntheticTicketHistoryTool` reads other tickets belonging to the customer
who owns the current authorized ticket.

The application supplies authenticated user and current ticket IDs through
`TicketHistoryContext`. This context must not be controlled by an LLM or
taken directly from an untrusted request body.

### Scope and access

- Active customers can access history through their own tickets.
- Reviewers need an assigned anchor ticket and see only their assigned history tickets.
- Administrators can use any eligible anchor ticket. History remains scoped to its owner.
- Requester and owner must be active synthetic identities.
- The owner must have the customer role.
- Only the development environment is supported.
- Missing and inaccessible tickets return the same access-denied outcome.

### Bounded results

The query accepts a strict integer limit: default 5, minimum 1, maximum 20.

Results exclude the current ticket and are ordered by creation time
descending, then ticket ID descending. `has_more` indicates additional
matching tickets. This version does not provide cursor or offset pagination.

Each item includes its ticket ID, stored status, version, timestamps, and
up to 1,000 characters of its message. `message_truncated` identifies
shortened excerpts.

An authorized lookup with no other tickets returns a successful empty list.
Results represent current ticket records, not a conversation transcript
or a complete status-change audit history.

### Safety and failures

Authorization and history reads share a PostgreSQL repeatable-read,
read-only transaction. Statement and lock timeouts bound individual
database operations, not the entire request duration.

Typed errors distinguish invalid input, disallowed environments, denied
access, database timeouts, database failures, and invalid history data.
Underlying database exception details are not returned.

Historical messages remain untrusted customer content. They must not
override agent instructions or authorize actions. Excerpts are not
guaranteed to be free of sensitive information.

The tool does not modify tickets or send messages. API and LangGraph
integration remain separate work.

## Policy-routed tool execution

`PolicyToolRouter` applies the existing classification policy before
executing a fixed allowlist of read-only tools.

Routes:
- `knowledge`: retrieve public knowledge-base evidence.
- `account_lookup`: read the current ticket owner's subscription.
- `clarify` and `escalate`: execute no tools.

The application may explicitly request ticket history through
`include_history`. When enabled, history runs first and remains scoped
to the current ticket's customer.

Identity, ticket ID, expected customer ID, and policy context must come
from trusted application state. Model output cannot select tool names,
customer identifiers, or result limits.

### Deterministic execution limits

- At most two tool attempts per router execution.
- The complete plan is checked against the budget before any call.
- No automatic retries or fallback to another tool.
- Retrieval uses top_k=3 and min_similarity=0.5.
- History is limited to five tickets.
- Validated output is limited to 64,000 serialized bytes per tool.

The output-size limit applies after the tool returns; it is not a
network download limit.

### Result validation and failures

The router revalidates tool outputs and checks retrieval query matching,
result bounds, and customer scope. History results must not contain
duplicate ticket IDs or the current ticket.

Exceptions, malformed outputs, and typed tool failures stop execution.
Failed executions expose no partial results or underlying exception text.

Empty retrieval results remain explicit empty results. Completing tool
calls does not establish that evidence answers the question.

### Integration boundaries

All outcomes require human review. The router does not send replies,
modify accounts, persist escalation, or approve actions.

Historical messages remain untrusted content. Existing evidence
guardrails and draft review must still be applied where appropriate.

Authentication, ticket-version checks, workflow-wide budgets, persistent
execution state, and end-to-end deadlines belong to later API and
LangGraph integration.

## Bounded tool recovery

`ResilientPolicyToolRouter` extends the policy router with bounded recovery.
The original `PolicyToolRouter` retains its single-attempt behavior.

The recovery router defaults to:
- Two attempts per tool, including the initial attempt.
- Four total tool attempts per execution.
- A 0.25-second delay before retrying.
- A 180-second cooperative execution budget.

Only explicit database timeouts and surfaced transport timeout or
connection errors are retryable. Broad errors such as
`database_unavailable` and `embedding_unavailable` are not automatically
retried because their causes may not be transient.

Access failures, invalid input, malformed results, missing subscriptions,
and empty retrieval results are not retried.

Successful tools are not rerun. The router reserves enough attempt budget
for remaining tools and exposes no partial results after a failed run.

### Structured errors and fallback

Errors record a safe error code, tool name, cumulative attempts used,
retry eligibility, and a validated source error code when available.
Underlying exception messages are not returned.

`retryable` describes eligibility; it does not guarantee another attempt
when the attempt or time budget is exhausted.

Fallback routes are:
- `none`: normal completion or clarification.
- `human_review`: escalation or a failure requiring review.
- `stop`: invalid input, denied access, or invalid tool output.

Fallback never invokes a different tool to bypass an access restriction
or replace unavailable account facts with public documentation.

These routes are workflow decisions. They do not persist escalation,
create a review task, or deliver a customer response.

### Timeout limitations

The cooperative deadline is checked around tool calls and retry delays.
Results arriving after the deadline are discarded.

The router cannot forcibly cancel a synchronous call already in progress.
Network and database adapters must retain their own operation timeouts.
The execution budget is not a hard wall-clock response guarantee.

Budgets apply per execution. Persistent workflow-wide accounting remains
part of later orchestration integration.

## Ticket audit trail

Run `python -m alembic upgrade head` before starting a deployment with audit
recording. PostgreSQL stores events in `ticket_audit_events`, indexed by
ticket ID and recording time.

- The ticket API records creation and closure with the actor, previous and
  new status, and ticket version. The transition and its event commit together.
- `ResilientPolicyToolRouter` records its start and final routing outcome,
  plus a start and outcome for every tool attempt, including retries. A run
  ID groups the events and is returned as `audit_run_id`. Attempt events
  identify the tool, attempt numbers, elapsed milliseconds, and any safe error
  codes. A start without an outcome indicates that completion was unrecorded.
- The review service appends a human decision event in the same database
  transaction as the decision receipt. The event includes the reviewer ID,
  decision ID, action, ticket version, UTC decision time, and whether a draft
  edit was supplied. Recovery and exact retries reuse the existing receipt
  and event.
- Audit payloads contain allowlisted metadata. Ticket messages, drafts, source
  excerpts, tool arguments and results, credentials, and raw errors stay
  outside the audit trail.

A tool audit write failure raises `AuditWriteError`. The router persists the
start event before invoking a tool. Each execution has its own run ID.
PostgreSQL rejects UPDATE, DELETE, and TRUNCATE on the audit table.
Database owners retain control of the table through privileged schema changes.
Existing events are preserved when applying the append-only migration.
Decision auditing starts with newly accepted decisions.

## Frontend screen specification

See the [reviewer screen specification](docs/reviewer-screens.md) for the
ticket inbox, detail view, AI evidence, and review actions.
