"use strict";

const reviewPanel = byId("ticket-review");
const reviewActions = byId("review-actions");
const reviewEditor = byId("review-editor");
const reviewNotice = byId("review-notice");
const reviewRefresh = byId("review-refresh");
const reviewRetry = byId("review-retry");
let reviewRequest;
let reviewData;
let pendingDecision;

function clearReview() {
  reviewRequest?.abort();
  reviewRequest = undefined;
  reviewData = undefined;
  pendingDecision = undefined;
  reviewPanel.open = false;
  byId("review-content").hidden = true;
  reviewActions.hidden = true;
  reviewEditor.hidden = true;
  reviewRefresh.hidden = true;
  reviewRetry.hidden = true;
  reviewNotice.textContent = "";
  for (const id of ["review-original-text", "review-approved-text", "review-fields", "review-record"]) {
    byId(id).replaceChildren();
  }
}

function renderReviewParagraphs(id, paragraphs) {
  const container = byId(id);
  container.replaceChildren();
  for (const paragraph of paragraphs) {
    const text = document.createElement("p");
    text.textContent = paragraph.text + " [" + paragraph.source_ids.join(", ") + "]";
    container.append(text);
  }
}

function setReviewBusy(busy) {
  for (const control of reviewPanel.querySelectorAll("button, textarea, input")) {
    control.disabled = busy;
  }
}

function renderReview(data) {
  reviewData = data;
  byId("review-content").hidden = false;
  byId("review-status").textContent = reviewLabels[data.status];
  byId("review-record").textContent = data.decided_at
    ? "Reviewed by " + data.reviewer_id + " · " + dateFormat.format(new Date(data.decided_at))
    : data.kind && data.kind !== "response"
      ? label(data.kind) + " review requires staff handling."
      : "";
  byId("review-original").hidden = !data.original_paragraphs.length;
  byId("review-approved").hidden = !data.approved_paragraphs.length;
  renderReviewParagraphs("review-original-text", data.original_paragraphs);
  renderReviewParagraphs("review-approved-text", data.approved_paragraphs);
  reviewEditor.hidden = true;
  reviewActions.hidden = !!pendingDecision || !data.allowed_actions.length;
  byId("review-approve").hidden = !data.allowed_actions.includes("approve");
  byId("review-edit").hidden = byId("review-approve").hidden;
  byId("review-reject").hidden = !data.allowed_actions.includes("reject");
  byId("review-escalate").hidden = !data.allowed_actions.includes("handoff");
  const workflowValues = byId("detail-workflow").querySelectorAll("dd");
  if (workflowValues[1]) workflowValues[1].textContent = reviewLabels[data.status];
}

function startDraftEdit() {
  const fields = byId("review-fields");
  fields.replaceChildren();
  for (const [index, paragraph] of reviewData.original_paragraphs.entries()) {
    const field = document.createElement("label");
    field.className = "review-field";
    field.textContent = "Paragraph " + (index + 1);
    const input = document.createElement("textarea");
    input.value = paragraph.text;
    input.required = true;
    input.maxLength = 1200;
    input.rows = 4;
    field.append(input);

    const references = document.createElement("fieldset");
    references.className = "review-fieldset";
    const legend = document.createElement("legend");
    legend.textContent = "Keep citations for paragraph " + (index + 1);
    references.append(legend);
    for (const source of paragraph.source_ids) {
      const option = document.createElement("label");
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.value = source;
      checkbox.checked = true;
      option.append(checkbox, source);
      references.append(option);
    }
    fields.append(field, references);
  }
  reviewActions.hidden = true;
  reviewEditor.hidden = false;
  fields.querySelector("textarea").focus();
}

function editedParagraphs() {
  const fields = byId("review-fields");
  const references = fields.querySelectorAll("fieldset");
  return Array.from(fields.querySelectorAll("textarea"), (input, index) => ({
    text: input.value.trim(),
    source_ids: Array.from(references[index].querySelectorAll("input:checked"), input => input.value),
  }));
}

async function reviewFetch(submission) {
  const request = new AbortController();
  reviewRequest = request;
  setReviewBusy(true);
  reviewRefresh.hidden = true;
  reviewRetry.hidden = true;
  reviewNotice.textContent = submission ? "Saving decision…" : "Loading review…";
  try {
    const path = "/tickets/staff/inbox/" + encodeURIComponent(selectedTicketId) + "/review";
    const headers = { Authorization: "Bearer " + token };
    const response = await fetch(submission ? path + "/decisions" : path, {
      headers: submission ? { ...headers, "Content-Type": "application/json" } : headers,
      method: submission ? "POST" : "GET",
      body: submission ? JSON.stringify(submission) : undefined,
      signal: request.signal,
      cache: "no-store",
    });
    if (request.signal.aborted) return;
    if (response.status === 401 || response.status === 403) {
      showConnect("Staff access is required. Reconnect to view the inbox.");
      return;
    }
    if (response.status === 404 || response.status === 409) {
      const stale = await response.json();
      if (request.signal.aborted) return;
      const lostAccess = response.status === 404;
      if (lostAccess || stale.detail === "stale_ticket") {
        clearDetail();
        byId("detail-notice").textContent = lostAccess
          ? "This ticket or review is no longer available. Reload to check your access."
          : "The ticket changed. Reload its details before reviewing again.";
        byId("detail-retry").hidden = false;
        if (lostAccess) loadPage();
        return;
      }
      pendingDecision = undefined;
      reviewData = undefined;
      byId("review-content").hidden = true;
      reviewNotice.textContent = "Your decision was not applied. Reload to see the current review.";
      reviewRefresh.hidden = false;
      return;
    }
    if (response.status === 422 && submission) {
      pendingDecision = undefined;
      reviewNotice.textContent = "The decision was rejected. Check the draft text and citations.";
      reviewActions.hidden = !reviewEditor.hidden;
      return;
    }
    if (!response.ok) throw new Error("Review request failed");

    const data = await response.json();
    if (request.signal.aborted) return;
    if (data.ticket_version !== detailVersion) {
      clearDetail();
      byId("detail-notice").textContent = "The ticket changed. Reload its details.";
      byId("detail-retry").hidden = false;
      return;
    }
    const recorded = pendingDecision && data.decision_id === pendingDecision.decision_id;
    const canRetry = pendingDecision && data.run_id === pendingDecision.run_id
      && data.content_sha256 === pendingDecision.reviewed_content_sha256
      && ["pending", "expired"].includes(data.status);
    const competing = pendingDecision && !recorded && !canRetry && data.decision_id;
    if (data.status !== "unavailable" && !canRetry) pendingDecision = undefined;
    renderReview(data);
    reviewNotice.textContent = recorded ? "Decision saved. " + reviewLabels[data.status] + "."
      : competing ? "Another decision was recorded. Your decision was not applied."
      : canRetry ? "The decision is not confirmed. You can retry the same submission."
      : "";
    reviewRetry.hidden = !canRetry;
    reviewRefresh.hidden = data.status !== "unavailable";
    if (recorded) clearEvidence();
  } catch {
    if (request.signal.aborted) return;
    reviewNotice.textContent = pendingDecision
      ? "The decision could not be confirmed. Reload the review before retrying."
      : "Could not load the review.";
    reviewActions.hidden = !!pendingDecision || reviewActions.hidden;
    if (pendingDecision) reviewEditor.hidden = true;
    reviewRefresh.hidden = false;
  } finally {
    if (reviewRequest === request) {
      reviewRequest = undefined;
      setReviewBusy(false);
    }
  }
}

function submitReview(action, paragraphs) {
  if (reviewRequest || pendingDecision || !reviewData?.allowed_actions.includes(action)) return;
  pendingDecision = {
    run_id: reviewData.run_id,
    ticket_version: reviewData.ticket_version,
    decision_id: crypto.randomUUID(),
    reviewed_content_sha256: reviewData.content_sha256,
    action,
    ...(paragraphs ? { edited_paragraphs: paragraphs } : {}),
  };
  reviewFetch(pendingDecision);
}

reviewPanel.addEventListener("toggle", () => {
  if (reviewPanel.open && detail.open && !reviewData && !reviewRequest) reviewFetch();
});
reviewRefresh.addEventListener("click", () => reviewFetch());
reviewRetry.addEventListener("click", () => reviewFetch(pendingDecision));
byId("review-edit").addEventListener("click", startDraftEdit);
byId("review-cancel").addEventListener("click", () => {
  reviewEditor.hidden = true;
  reviewActions.hidden = false;
  byId("review-edit").focus();
});
byId("review-evidence-link").addEventListener("click", () => {
  evidencePanel.open = true;
  evidencePanel.querySelector("summary").focus();
  evidencePanel.scrollIntoView({block: "nearest"});
});
byId("review-approve").addEventListener("click", () => submitReview("approve"));
byId("review-reject").addEventListener("click", () => {
  if (window.confirm("Reject this review?")) submitReview("reject");
});
byId("review-escalate").addEventListener("click", () => {
  if (window.confirm("Escalate this review for staff handling?")) submitReview("handoff");
});
reviewEditor.addEventListener("submit", (event) => {
  event.preventDefault();
  const paragraphs = editedParagraphs();
  if (paragraphs.some(paragraph => !paragraph.text || !paragraph.source_ids.length)) {
    reviewNotice.textContent = "Each paragraph needs text and at least one citation.";
    return;
  }
  submitReview("approve", paragraphs);
});
