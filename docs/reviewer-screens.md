# ResolveAI reviewer screens

This specification defines the staff interface for finding a ticket, reviewing
AI evidence, and recording a human decision. The initial interface is
English-language. Customer-facing ticket screens use the public API response.

| Role | Ticket scope | Staff controls |
|---|---|---|
| Support agent | Tickets assigned to the authenticated agent | Inspect evidence and record review decisions on assigned tickets |
| Administrator | All tickets | Review tickets and assign or unassign active support agents |
| Customer | Own tickets in the public UI | View public ticket data and edit an open ticket message |

The server checks scope on every read and action. A ticket ID or review run ID
in the URL grants no access.

## 1. Ticket inbox

**Route** `/inbox` (staff interface)

- Put status, category, and priority filters above a paginated list ordered by
  creation time, newest first. Keep filters and page position when returning
  from a ticket. Reset to the first page when a filter changes.
- Each row shows a short ticket ID, a scroll-free plain-text message preview,
  ticket status, and updated time. Once the staff API exposes them, show
  category, priority, and assigned agent. Use explicit labels for unassigned
  and uncategorized tickets. Keep the ticket status separate from review state.
- Open a row to view ticket details. Administrators can identify unassigned
  tickets and navigate to assignment controls on the detail screen.
- Show distinct loading, empty inbox, no filter matches, and load-failed states.
  Offer **Clear filters** for no matches and **Retry** for failed reads.
  Show pagination without a total count when the server supplies no count.

## 2. Ticket details

**Route** `/tickets/:ticketId`

- Show the ticket ID, status, customer message, created and updated times,
  and the current ticket version. Label the customer message as customer
  content and render it as plain text. Staff-only category, priority,
  assignment, and a safe escalation reason depend on the staff API.
- Show the current review separately. Link to **AI evidence** and **Review**
  only when the server returns an authorized review run for this ticket.
  Distinguish a missing review from a review lookup failure.
- Allow authorized staff to update priority while the ticket is editable and
  close a resolved ticket. Administrators get **Assign reviewer** with an
  active agent picker and an **Unassign** option. Use the current ticket
  version in each write. Show the selected agent and new version only after
  the server confirms the assignment.
- On a stale version, fetch the current ticket and ask the user to review the
  change before submitting again. If access was revoked, clear the ticket and
  its review data from the screen and return to the inbox.

## 3. AI evidence

**Route** `/tickets/:ticketId/reviews/:runId/evidence`

- Show the evidence outcome first. For a supported draft, list the cited
  passages with source IDs matching the draft, document titles, section paths,
  and document versions. Link each passage to the exact source commit when
  the server provides a validated source URL.
- Label verified account facts separately from published policy. Display only
  the fields authorized for this ticket. Treat quoted passages as plain text.
  The UI needs server-provided, sanitized excerpts for conflict inspection.
- For contradictory sources, lead with **Sources disagree** and show the
  competing claims with provenance when available. Send the reviewer to human
  handling. For insufficient evidence, show **Evidence is insufficient**.
  For a tool failure, show **Evidence could not be loaded** with a safe reason
  and retry for a failed read. Keep **Approve** unavailable in these states.
- Show a concise handoff message for sensitive cases. Exclude credentials, raw
  tool payloads, model prompts, internal reasoning, and error traces.

## 4. Reviewer actions

**Route** `/tickets/:ticketId/reviews/:runId`

- A pending response review shows the original draft and links to its evidence.
  **Edit draft** starts a local edit and preserves the original for comparison.
  Let the reviewer change text and remove unused citations while retaining
  source identity and provenance for citations they keep.
- **Approve** submits the displayed draft. **Approve edited draft** submits the
  edited version. **Reject** and **Hand off** are separate actions. Refund,
  account-change, and security requests offer **Reject** and **Hand off**;
  keep approval unavailable. A successful approval displays
  **Approved for delivery**. Show **Handed off** after the server records that
  decision, with any queue assignment shown only when it exists.
- Use the persisted item identity and reviewed content hash from the server.
  Bind each submission to one decision ID and disable the action buttons
  while it is in flight. If the outcome is uncertain, reload the review first.
  Retry the exact request with the same ID when appropriate.
- Show the accepted action, reviewer, and timestamp on completed reviews.
  Display the approved text read-only. For stale, expired, or already-decided
  reviews, prevent edits and fetch the latest state. If a competing decision
  won, show that result and a notice that the local action was not applied.

## Backend availability

| UI need | Current support |
|---|---|
| Inbox and ticket details | Ticket list and detail APIs return the public ticket shape. Status, category, and priority filters exist. A scoped staff response is needed for assignment, category, priority, and escalation metadata. |
| Priority, close, and administrator assignment | Ticket APIs support these versioned actions. The reviewer picker needs a scoped directory of active support agents. |
| Find a ticket's current review | Needs an authenticated API for review discovery. The internal review service reads a persisted run by ID. |
| Evidence | Cited draft sources are stored in review state. An authorized evidence response must provide safe summaries for blocked outcomes. The current conflict guardrail abstains and does not expose competing quotes to the UI. |
| Approve, edit, reject, and hand off | The review service accepts these decisions internally and persists outcomes. An authenticated staff API must connect it to the UI. Customer delivery is a separate operation. |

## UI acceptance checks

- A reviewer sees assigned tickets. An administrator can assign an unassigned
  ticket and the reviewer can open it after refreshing. Customers cannot open
  a staff screen through a direct link.
- Status labels, controls, and evidence links work with keyboard navigation.
  Errors are announced, and labels convey status without relying on color.
  On narrow screens, stack the draft and evidence without losing either.
- Contradictory evidence and sensitive requests cannot reach approval.
- Stale data, expired reviews, and lost access clear or disable unsafe controls.
  An uncertain network result or a double click cannot produce two decisions.
- A saved review reopens with its persisted outcome, including any accepted
  edit. The customer-facing view does not display staff evidence or audit data.

See [workflow states](agent-workflow.md) and [escalation rules](escalation-policy.md).
