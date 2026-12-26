"use strict";

const analyticsPanel = byId("ticket-analytics");
const analyticsRefresh = byId("analytics-refresh");
const analyticsContent = byId("analytics-content");
const analyticsNotice = byId("analytics-notice");
const analyticsNumber = new Intl.NumberFormat();
const analyticsPercent = new Intl.NumberFormat(undefined, {
  style: "percent",
  maximumFractionDigits: 1,
});
let analyticsRequest;

function clearAnalytics() {
  analyticsRequest?.abort();
  analyticsRequest = undefined;
  analyticsPanel.open = false;
  analyticsContent.hidden = true;
  analyticsRefresh.disabled = false;
  analyticsNotice.textContent = "";
  for (const id of ["total", "response", "approval", "rate", "acceptance-note", "statuses"]) {
    byId("analytics-" + id).replaceChildren();
  }
}

function formatDuration(seconds) {
  const [value, unit] = seconds >= 3600 ? [seconds / 3600, "hr"]
    : seconds >= 60 ? [seconds / 60, "min"] : [seconds, "sec"];
  return new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 }).format(value)
    + " " + unit;
}

function renderAnalytics(data) {
  byId("analytics-total").textContent = analyticsNumber.format(data.total_tickets);
  byId("analytics-response").textContent = data.average_first_response_seconds === null
    ? "Not tracked" : formatDuration(data.average_first_response_seconds);
  byId("analytics-approval").textContent = data.average_first_approval_seconds === null
    ? "No approvals recorded."
    : "Average to first approval: " + formatDuration(data.average_first_approval_seconds)
      + " across " + analyticsNumber.format(data.tickets_with_approval) + " tickets.";

  byId("analytics-rate").textContent = data.suggestion_acceptance_rate === null
    ? "No decisions" : analyticsPercent.format(data.suggestion_acceptance_rate);
  const summary = data.reviewed_suggestions
    ? analyticsNumber.format(data.accepted_suggestions) + " approved of "
      + analyticsNumber.format(data.reviewed_suggestions) + " decided suggestions."
    : "No classified suggestion decisions yet.";
  byId("analytics-acceptance-note").textContent = data.unclassified_review_decisions
    ? summary + " Older decisions without a review type are excluded."
    : summary;

  const statuses = byId("analytics-statuses");
  statuses.replaceChildren();
  for (const item of data.status_mix) {
    const row = document.createElement("li");
    const name = document.createElement("span");
    name.textContent = label(item.status);
    const meter = document.createElement("meter");
    meter.min = 0;
    meter.max = data.total_tickets || 1;
    meter.value = item.count;
    meter.setAttribute("aria-hidden", "true");
    const count = document.createElement("span");
    count.textContent = analyticsNumber.format(item.count);
    row.append(name, meter, count);
    statuses.append(row);
  }
}

async function loadAnalytics() {
  if (!token) return;
  analyticsRequest?.abort();
  const request = new AbortController();
  analyticsRequest = request;
  analyticsContent.hidden = true;
  analyticsRefresh.disabled = true;
  analyticsNotice.textContent = "Loading ticket analytics…";
  try {
    const data = await inboxApi.analytics(token, request.signal);
    if (request.signal.aborted) return;
    renderAnalytics(data);
    analyticsContent.hidden = false;
    analyticsNotice.textContent = data.total_tickets ? "" : "No tickets match your access.";
  } catch (error) {
    if (request.signal.aborted) return;
    if (error.status === 401 || error.status === 403) {
      showConnect("Staff access is required. Reconnect to view the inbox.");
      return;
    }
    analyticsNotice.textContent = requestErrorMessage(error, "Could not load ticket analytics.");
  } finally {
    if (analyticsRequest === request) {
      analyticsRequest = undefined;
      analyticsRefresh.disabled = false;
    }
  }
}

analyticsPanel.addEventListener("toggle", () => {
  if (analyticsPanel.open) loadAnalytics();
});
analyticsRefresh.addEventListener("click", loadAnalytics);
