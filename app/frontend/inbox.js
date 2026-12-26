"use strict";

const byId = (id) => document.getElementById(id);
const label = (value, fallback) => value
  ? value.replaceAll("_", " ").replace(/^./, (first) => first.toUpperCase())
  : fallback;
const choices = {
  status: [
    "open", "processing", "awaiting_review", "waiting_on_customer",
    "escalated", "resolved", "closed", "failed",
  ],
  priority: ["low", "normal", "high", "urgent"],
  category: [
    "billing_and_subscription", "account_and_access", "technical_issues",
    "product_guidance", "security", "other",
  ],
};
const views = {
  all: {},
  review: { status: "awaiting_review" },
  escalated: { status: "escalated" },
  urgent: { priority: "urgent" },
};
const dateFormat = new Intl.DateTimeFormat(undefined, {
  dateStyle: "medium",
  timeStyle: "short",
});
const pageSize = 20;
const filters = byId("filters");
const viewsButtons = document.querySelectorAll("[data-view]");
const detail = byId("detail");
let token = "";
let applied = {};
let offset = 0;
let pending;
let detailRequest;
let selectedTicketId;
let detailVersion;
let evidenceRequest;
let evidenceLoaded = false;
const evidencePanel = byId("ai-evidence");

const filterLabels = {
  status: "All statuses",
  priority: "All priorities",
  category: "All categories",
};
for (const [key, values] of Object.entries(choices)) {
  const select = byId(key);
  select.add(new Option(filterLabels[key], ""));
  for (const value of values) select.add(new Option(label(value), value));
}

function showNotice(message, retry = false) {
  byId("notice").textContent = message;
  byId("retry").hidden = !retry;
}

function clearResults() {
  byId("results").hidden = true;
  byId("paging").hidden = true;
  byId("rows").replaceChildren();
}

function showConnect(message) {
  pending?.abort();
  token = "";
  clearResults();
  detailRequest?.abort();
  detail.close();
  clearDetail();
  byId("inbox").hidden = true;
  byId("disconnect").hidden = true;
  byId("connect").hidden = false;
  showNotice(message);
  byId("token").focus();
}

function apply(values) {
  applied = Object.fromEntries(Object.entries(values).filter(([, value]) => value));
  offset = 0;
  for (const button of viewsButtons) {
    const preset = views[button.dataset.view];
    const entries = Object.entries(preset);
    const matches = entries.length === Object.keys(applied).length
      && entries.every(([key, value]) => applied[key] === value);
    button.setAttribute("aria-pressed", String(matches));
  }
  loadPage();
}

function setView(view) {
  filters.reset();
  for (const [key, value] of Object.entries(view)) byId(key).value = value;
  apply(view);
}

const reviewLabels = {
  not_started: "No review for this version",
  not_applicable: "Not applicable",
  pending: "Waiting for reviewer",
  expired: "Review expired",
  approved_for_delivery: "Approved for delivery",
  rejected: "Rejected",
  handed_off: "Handed off",
  unavailable: "Review status unavailable",
};
const decisionLabels = {
  approve: "Review approved for delivery",
  reject: "Review rejected",
  handoff: "Review handed off",
};

function renderMetadata(id, metadata) {
  const list = byId(id);
  list.replaceChildren();
  for (const [key, value] of metadata) {
    const group = document.createElement("div");
    const term = document.createElement("dt");
    const description = document.createElement("dd");
    term.textContent = key;
    description.textContent = value;
    group.append(term, description);
    list.append(group);
  }
}

const evidenceSourceMessages = {
  available: "Citations for ticket version ",
  not_recorded: "No cited sources recorded for this ticket version.",
  handoff_required: "This case requires staff handoff.",
  unavailable: "Cited sources could not be loaded.",
};

function clearEvidence() {
  evidenceRequest?.abort();
  evidenceRequest = undefined;
  evidenceLoaded = false;
  evidencePanel.open = false;
  byId("evidence-content").hidden = true;
  byId("evidence-retry").hidden = true;
  for (const id of ["notice", "source-status", "activity-note", "sources", "steps", "tools", "errors"]) {
    byId("evidence-" + id).replaceChildren();
  }
}

function renderActivity(id, entries, emptyMessage) {
  const list = byId(id);
  list.replaceChildren();
  if (!entries.length) {
    const item = document.createElement("li");
    item.textContent = emptyMessage;
    list.append(item);
    return;
  }
  for (const [entry, summary] of entries) {
    const item = document.createElement("li");
    const time = document.createElement("time");
    time.dateTime = entry.recorded_at;
    time.textContent = dateFormat.format(new Date(entry.recorded_at))
      + " · Run " + entry.run_id.slice(0, 8);
    item.append(summary, time);
    list.append(item);
  }
}

function renderEvidence(data) {
  const status = evidenceSourceMessages[data.source_status];
  byId("evidence-source-status").textContent = data.source_status === "available"
    ? status + data.ticket_version + "."
    : status;

  const sources = byId("evidence-sources");
  sources.replaceChildren();
  for (const source of data.sources) {
    const item = document.createElement("li");
    const title = document.createElement("strong");
    const context = document.createElement("p");
    const quote = document.createElement("blockquote");
    title.textContent = source.source_id + " · " + source.title;
    context.className = "muted";
    context.textContent = [...source.section_path, "Version " + source.document_version].join(" · ");
    quote.textContent = source.quote;
    item.append(title, context, quote);
    if (/^https:\/\/github\.com\/parmisu\/resolve-ai\/blob\/[0-9a-f]{40}\/data\/knowledge_base\//.test(source.source_url)) {
      const link = document.createElement("a");
      link.href = source.source_url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = "Open source at this commit";
      item.append(link);
    }
    sources.append(item);
  }

  byId("evidence-activity-note").textContent = data.older_activity_available
    ? "Showing recent activity across ticket runs. Older records are available in the audit log."
    : "Recorded activity across ticket runs.";
  renderActivity("evidence-steps", data.workflow_steps.map((step) => [
    step,
    label(step.route) + " · " + label(step.status)
      + (step.status === "failed" && step.reason ? " · " + label(step.reason) : "")
      + (step.fallback && step.fallback !== "none" ? " · Next: " + label(step.fallback) : ""),
  ]), "No workflow steps recorded.");
  renderActivity("evidence-tools", data.tool_calls.map((call) => [
    call,
    label(call.tool) + " · Attempt " + call.attempt + " · " + label(call.outcome)
      + (call.duration_ms === null ? "" : " · " + call.duration_ms + " ms"),
  ]), "No tool calls recorded.");
  renderActivity("evidence-errors", data.tool_calls.filter((call) => call.error_code).map((call) => [
    call,
    label(call.tool) + " · Attempt " + call.attempt + " · " + label(call.error_code)
      + (call.retryable ? " · Retryable" : ""),
  ]), "No tool errors recorded.");
  byId("evidence-content").hidden = false;
}

async function loadEvidence() {
  if (evidenceRequest || evidenceLoaded) return;
  const request = new AbortController();
  evidenceRequest = request;
  const notice = byId("evidence-notice");
  const retry = byId("evidence-retry");
  retry.hidden = true;
  notice.textContent = "Loading AI evidence…";
  try {
    const path = "/tickets/staff/inbox/" + encodeURIComponent(selectedTicketId) + "/evidence";
    const response = await fetch(path, {
      headers: { Authorization: "Bearer " + token },
      signal: request.signal,
      cache: "no-store",
    });
    if (request.signal.aborted) return;
    if (response.status === 401 || response.status === 403) {
      showConnect("Staff access is required. Reconnect to view the inbox.");
      return;
    }
    if (response.status === 404) {
      clearDetail();
      byId("detail-notice").textContent = "This ticket is no longer available in your inbox.";
      loadPage();
      return;
    }
    if (!response.ok) throw new Error("Evidence request failed");
    const data = await response.json();
    if (request.signal.aborted) return;
    if (data.ticket_version !== detailVersion) {
      clearDetail();
      byId("detail-notice").textContent = "This ticket changed. Reload its details.";
      byId("detail-retry").hidden = false;
      return;
    }
    renderEvidence(data);
    notice.textContent = "";
    retry.hidden = data.source_status !== "unavailable";
    evidenceLoaded = retry.hidden;
  } catch {
    if (request.signal.aborted) return;
    notice.textContent = "Could not load AI evidence.";
    retry.hidden = false;
  } finally {
    if (evidenceRequest === request) evidenceRequest = undefined;
  }
}

evidencePanel.addEventListener("toggle", () => {
  if (evidencePanel.open && detail.open && !byId("detail-content").hidden) loadEvidence();
});
byId("evidence-retry").addEventListener("click", loadEvidence);

function clearDetail() {
  clearReview();
  clearEvidence();
  detailVersion = undefined;
  byId("detail-content").hidden = true;
  for (const id of ["detail-workflow", "detail-classification", "detail-timeline"]) {
    byId(id).replaceChildren();
  }
  byId("detail-message").textContent = "";
  byId("detail-timeline-note").textContent = "";
  byId("detail-retry").hidden = true;
}

function renderDetail(ticket) {
  detailVersion = ticket.version;
  renderMetadata("detail-workflow", [
    ["Ticket status", label(ticket.status)],
    ["Human review", reviewLabels[ticket.review_status]],
    ["Assigned agent", ticket.assigned_agent_id ?? "Unassigned"],
    ["Version", ticket.version],
    ["Created", dateFormat.format(new Date(ticket.created_at))],
    ["Updated", dateFormat.format(new Date(ticket.updated_at))],
  ]);
  renderMetadata("detail-classification", [
    ["Category", label(ticket.category, "Uncategorized")],
    ["Priority", label(ticket.priority, "Not set")],
    ["Mandatory escalation", ticket.mandatory_escalation ? "Required" : "Not flagged"],
  ]);
  byId("detail-message").textContent = ticket.message;

  const timeline = byId("detail-timeline");
  for (const event of ticket.timeline) {
    const item = document.createElement("li");
    const summary = document.createElement("span");
    const time = document.createElement("time");
    if (event.type === "review_decision") {
      summary.textContent = decisionLabels[event.action] + " · v" + event.ticket_version;
    } else {
      summary.textContent = event.from_status
        ? label(event.from_status) + " → " + label(event.to_status)
        : "Ticket created · " + label(event.to_status);
    }
    time.dateTime = event.recorded_at;
    time.textContent = dateFormat.format(new Date(event.recorded_at));
    item.append(summary, time);
    timeline.append(item);
  }
  if (!ticket.timeline.length) {
    byId("detail-timeline-note").textContent = "No recorded timeline events.";
  } else if (ticket.older_events_available) {
    byId("detail-timeline-note").textContent = "Showing the 50 most recent events.";
  }
  byId("detail-content").hidden = false;
}

async function loadDetail() {
  detailRequest?.abort();
  const request = new AbortController();
  detailRequest = request;
  clearDetail();
  const notice = byId("detail-notice");
  notice.textContent = "Loading ticket details…";
  try {
    const response = await fetch("/tickets/staff/inbox/" + encodeURIComponent(selectedTicketId), {
      headers: { Authorization: "Bearer " + token },
      signal: request.signal,
      cache: "no-store",
    });
    if (request.signal.aborted) return;
    if (response.status === 401 || response.status === 403) {
      showConnect("Staff access is required. Reconnect to view the inbox.");
      return;
    }
    if (response.status === 404) {
      notice.textContent = "This ticket is no longer available in your inbox.";
      loadPage();
      return;
    }
    if (!response.ok) throw new Error("Ticket request failed");
    const ticket = await response.json();
    if (request.signal.aborted) return;
    renderDetail(ticket);
    notice.textContent = "";
  } catch {
    if (request.signal.aborted) return;
    clearDetail();
    notice.textContent = "Could not load ticket details.";
    byId("detail-retry").hidden = false;
  } finally {
    if (detailRequest === request) detailRequest = undefined;
  }
}

function openTicket(ticketId) {
  selectedTicketId = ticketId;
  detail.showModal();
  loadDetail();
}

byId("detail-retry").addEventListener("click", loadDetail);
detail.addEventListener("close", () => {
  if (detail.open) return;
  detailRequest?.abort();
  selectedTicketId = undefined;
  clearDetail();
});

function addCell(row, heading, value, badge) {
  const cell = row.insertCell();
  cell.dataset.label = heading;
  const span = document.createElement("span");
  if (badge) {
    span.className = "badge";
    span.dataset.kind = badge;
  }
  span.textContent = value;
  cell.append(span);
}

function renderRows(items, hasMore) {
  if (!items.length && !offset) {
    showNotice(Object.keys(applied).length
      ? "No tickets match these filters."
      : "There are no tickets in your inbox.");
    return;
  }

  for (const ticket of items) {
    const row = byId("rows").insertRow();
    const cell = row.insertCell();
    const button = document.createElement("button");
    button.type = "button";
    button.className = "ticket-link";
    const shortId = document.createElement("span");
    shortId.className = "ticket-id";
    shortId.textContent = "#" + ticket.id.slice(0, 8);
    const preview = document.createElement("span");
    preview.className = "message-preview";
    preview.textContent = ticket.message;
    button.append(shortId, preview);
    button.addEventListener("click", () => openTicket(ticket.id));
    cell.append(button);
    addCell(row, "Status", label(ticket.status), ticket.status);
    addCell(row, "Priority", label(ticket.priority, "Not set"), ticket.priority);
    addCell(row, "Category", label(ticket.category, "Uncategorized"));
    addCell(row, "Assignment", ticket.assigned_agent_id ? "Assigned" : "Unassigned");
    addCell(row, "Updated", dateFormat.format(new Date(ticket.updated_at)));
  }

  byId("results").hidden = items.length === 0;
  byId("paging").hidden = !offset && !hasMore;
  byId("page").textContent = "Page " + (offset / pageSize + 1);
  byId("previous").disabled = offset === 0;
  byId("next").disabled = !hasMore;
  showNotice(items.length
    ? "Showing tickets " + (offset + 1) + "–" + (offset + items.length) + "."
    : "This page is empty. Go back to the previous page.");
}

async function loadPage() {
  if (!token) return;
  pending?.abort();
  const request = new AbortController();
  pending = request;
  clearResults();
  showNotice("Loading tickets…");
  const params = new URLSearchParams({ ...applied, limit: pageSize, offset });
  try {
    const response = await fetch("/tickets/staff/inbox?" + params, {
      headers: { Authorization: "Bearer " + token },
      signal: request.signal,
      cache: "no-store",
    });
    if (request.signal.aborted) return;
    if (response.status === 401 || response.status === 403) {
      showConnect(response.status === 401
        ? "The development token was rejected. Check the token and try again."
        : "A support agent or administrator token is required.");
      return;
    }
    if (!response.ok) throw new Error("Inbox request failed");
    const page = await response.json();
    if (!request.signal.aborted) renderRows(page.items, page.has_more);
  } catch {
    if (!request.signal.aborted) showNotice("Could not load tickets.", true);
  } finally {
    if (pending === request) pending = undefined;
  }
}

byId("connect").addEventListener("submit", (event) => {
  event.preventDefault();
  token = byId("token").value.trim();
  if (!token) {
    showNotice("Enter a staff development token.");
    return;
  }
  byId("token").value = "";
  byId("connect").hidden = true;
  byId("disconnect").hidden = false;
  byId("inbox").hidden = false;
  setView(views.all);
  byId("query").focus();
});
byId("disconnect").addEventListener("click", () => showConnect(""));
filters.addEventListener("submit", (event) => {
  event.preventDefault();
  apply({
    q: byId("query").value.trim(),
    status: byId("status").value,
    priority: byId("priority").value,
    category: byId("category").value,
  });
});
for (const button of viewsButtons) {
  button.addEventListener("click", () => setView(views[button.dataset.view]));
}
byId("clear").addEventListener("click", () => setView(views.all));
byId("retry").addEventListener("click", loadPage);
byId("previous").addEventListener("click", () => {
  offset -= pageSize;
  loadPage();
});
byId("next").addEventListener("click", () => {
  offset += pageSize;
  loadPage();
});
