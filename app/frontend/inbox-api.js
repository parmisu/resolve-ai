"use strict";

class InboxApiError extends Error {
  constructor(status, detail) {
    super("Inbox API request failed.");
    this.status = status;
    this.detail = detail;
  }
}

class InboxConfigError extends Error {}

const inboxApi = (() => {
  const inboxPath = "/tickets/staff/inbox";
  let baseRequest;

  async function loadBase() {
    try {
      const response = await fetch("/inbox-config", {
        cache: "no-store",
        credentials: "omit",
        redirect: "error",
      });
      if (!response.ok) throw new InboxConfigError();
      const config = await response.json();
      if (typeof config.api_base_url !== "string") throw new InboxConfigError();
      return config.api_base_url;
    } catch {
      baseRequest = undefined;
      throw new InboxConfigError("Could not load the inbox connection settings.");
    }
  }

  const ticketPath = (id) => inboxPath + "/" + encodeURIComponent(id);

  async function request(path, token, signal, body) {
    const base = await (baseRequest ??= loadBase());
    if (signal.aborted) throw signal.reason;
    const headers = { Authorization: "Bearer " + token, Accept: "application/json" };
    if (body !== undefined) headers["Content-Type"] = "application/json";
    const response = await fetch(base + path, {
      headers,
      method: body === undefined ? "GET" : "POST",
      body: body === undefined ? undefined : JSON.stringify(body),
      signal,
      cache: "no-store",
      credentials: "omit",
      redirect: "error",
    });
    if (!response.ok) {
      const error = await response.json().catch(() => null);
      throw new InboxApiError(response.status, error?.detail);
    }
    return response.json();
  }

  return {
    analytics: (token, signal) => request(inboxPath + "/analytics", token, signal),
    list: (params, token, signal) => request(inboxPath + "?" + new URLSearchParams(params), token, signal),
    detail: (id, token, signal) => request(ticketPath(id), token, signal),
    evidence: (id, token, signal) => request(ticketPath(id) + "/evidence", token, signal),
    review: (id, token, signal) => request(ticketPath(id) + "/review", token, signal),
    decide: (id, data, token, signal) => request(ticketPath(id) + "/review/decisions", token, signal, data),
  };
})();
