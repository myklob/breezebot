// Talks to whichever backend config.js points at: the Python server on this
// machine, or the hosted Worker. Same REST contract either way (docs/API.md).

const BASE = String(window.BREEZEBOT_API_URL || "").replace(/\/+$/, "");
// A backend on another origin only sees our session cookie if we ask.
const CREDENTIALS = BASE ? "include" : "same-origin";

export class ApiError extends Error {
  constructor(status, detail, body) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
    this.code = body && typeof body === "object" ? body.error : undefined;
    this.body = body;
  }
}

let onUnauthorized = () => {};
export function setUnauthorizedHandler(fn) { onUnauthorized = fn; }

function detailOf(body, status) {
  if (body && typeof body === "object") {
    const d = body.detail;
    if (typeof d === "string") return d;
    // FastAPI's own validation errors arrive as a list.
    if (Array.isArray(d) && d.length) {
      return d.map((e) => (e && e.msg ? `${(e.loc || []).slice(1).join(".")}: ${e.msg}` : String(e))).join("; ");
    }
  }
  if (status === 0) return "Can't reach BreezeBot. Check your connection.";
  return `Request failed (${status}).`;
}

// Longer than the backend waits for the weather service. Without a limit, one
// request that never ends would hold up every later save.
const TIMEOUT_MS = 60_000;

async function request(method, path, body, { quiet401 = false, keepalive = false } = {}) {
  const init = {
    method, keepalive, credentials: CREDENTIALS, headers: { Accept: "application/json" },
    signal: AbortSignal.timeout?.(TIMEOUT_MS),
  };
  if (method !== "GET") {
    // State-changing requests always carry a JSON body; the hosted backend
    // relies on the content type as part of its cross-site request check.
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body ?? {});
  }
  let response;
  let text;
  try {
    response = await fetch(BASE + path, init);
    text = await response.text();
  } catch {
    throw new ApiError(0, detailOf(null, 0), null);
  }
  let data = null;
  if (text) {
    try { data = JSON.parse(text); } catch { data = null; }
  }
  if (!response.ok) {
    if (response.status === 401 && !quiet401) onUnauthorized();
    throw new ApiError(response.status, detailOf(data, response.status), data);
  }
  return data;
}

const get = (path) => request("GET", path);
const post = (path, body, opts) => request("POST", path, body, opts);

export const api = {
  base: BASE,
  session: () => get("/api/session"),
  status: () => get("/api/status"),
  preferences: () => get("/api/preferences"),
  // keepalive: a change made just before closing the tab still gets there.
  savePreferences: (patch) => request("PUT", "/api/preferences", patch, { keepalive: true }),
  presets: () => get("/api/presets"),
  lookup: (address) => post("/api/location/lookup", { address }),
  setIndoor: (temperature_f) => post("/api/indoor-temp", { temperature_f }),
  history: (days = 30) => get(`/api/history?days=${days}`),
  savings: () => get("/api/savings"),
  pushKey: () => get("/api/push/public-key"),
  pushSubscribe: (subscription) => post("/api/push/subscribe", subscription),
  pushUnsubscribe: (endpoint) => post("/api/push/unsubscribe", { endpoint }),
  testNotification: () => post("/api/notifications/test"),
  deleteAccount: () => request("DELETE", "/api/account"),
  quit: () => post("/api/quit"),
  auth: {
    // A failed sign-in is an answer, not a lost session, so no 401 redirect.
    google: (credential) => post("/auth/google", { credential }, { quiet401: true }),
    apple: (payload) => post("/auth/apple", payload, { quiet401: true }),
    magicSend: (email) => post("/auth/magic-link/send", { email }, { quiet401: true }),
    magicVerify: (token) => post("/auth/magic-link/verify", { token }, { quiet401: true }),
    link: (link_token) => post("/auth/link", { link_token }),
    logout: (endpoint) => post("/auth/logout", { endpoint }, { quiet401: true }),
  },
};
