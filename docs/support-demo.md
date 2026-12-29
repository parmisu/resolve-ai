# ResolveAI support demo

Run the demo from a Git checkout with `APP_ENV=development`, the Python
environment installed, and a development token for `synthetic:support-agent`
or `synthetic:administrator`. The script seeds fictional records if needed.
Each run adds four assigned tickets with a fresh search label and leaves
human decisions ready for the presenter.

```bash
docker compose up -d --wait db
.venv/bin/python -m alembic upgrade head
.venv/bin/python -m app.demo
.venv/bin/python -m uvicorn app.main:app --reload --port 8005
```

Open [Ticket inbox](http://127.0.0.1:8005/inbox), connect with the staff
development token, select **All tickets**, and search for the
`Support demo …` label printed by the script.

| Step | Ticket | What to show |
|---|---|---|
| 1. Routine question | Routine question + approval | Open **AI evidence** and show the successful retrieval, the quoted invitation instructions, and the link to the exact knowledge-base revision. |
| 2. Account lookup | Account lookup | Open **AI evidence** and show the successful subscription tool call. The script prints the fictional account's plan. The inbox audit panel displays tool metadata and omits account details. |
| 3. Manual escalation | Manual escalation | In **AI evidence**, show the handoff route and the absence of tool calls. Open **Human review**, choose **Escalate**, and confirm. The panel displays **Handed off** and the timeline records the decision when the details are reopened. |
| 4. Approval | Routine question + approval | Open **Human review**, compare the cited draft with the source, and choose **Approve**. The panel displays **Approved for delivery**, the reviewer's ID, and the decision time. Reopen the details to show that the approval was persisted. |
| 5. Error recovery | Error recovery | Open **AI evidence**. Show the retryable `dependency_timeout` on attempt 1, successful retrieval on attempt 2, and the resulting cited draft in **Human review**. |

The demo supplies a scripted classification, a retrieval fixture built from
committed knowledge-base passages, and prewritten draft text. This setup runs
without Ollama or embeddings. The router, the scoped subscription lookup,
bounded retry, audit records, review checkpoints, and Inbox decision
endpoints use the application implementations. The timeout is simulated.
Approvals record readiness for delivery. The demo sends no customer replies
and performs no refund or subscription changes.

If a review has already been decided or has expired, run `app.demo` again and
search for the new label. Use a development database so its tickets are
clearly separate from real support work.
