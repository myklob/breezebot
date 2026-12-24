/**
 * Request and response plumbing shared by the routes: JSON bodies with a
 * size limit, errors in the shape docs/API.md promises, and outbound
 * requests that are counted and time out.
 */

/** An error that should reach the client as `{detail, error?, …}`. */
export class HttpError extends Error {
  constructor(
    readonly status: number,
    readonly detail: string,
    /** Stable machine-readable code, on auth errors. */
    readonly code?: string,
    readonly extra: Record<string, unknown> = {},
  ) {
    super(detail);
  }

  body(): Record<string, unknown> {
    return { ...(this.code ? { error: this.code } : {}), detail: this.detail, ...this.extra };
  }
}

export function unprocessable(detail: string): HttpError {
  return new HttpError(422, detail);
}

export function json(data: unknown, status = 200, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      // Every response here is about one signed-in person: never cache it.
      "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
      ...headers,
    },
  });
}

/** Settings documents are a few kilobytes; nothing legitimate comes close. */
export const MAX_BODY_BYTES = 64 * 1024;

export type JsonObject = Record<string, unknown>;

export function isObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/**
 * Read a JSON object from the request body, refusing anything over
 * `maxBytes`. An empty body reads as `{}` so endpoints that take no
 * arguments don't need one.
 */
export async function readJsonObject(
  request: Request,
  maxBytes: number = MAX_BODY_BYTES,
): Promise<JsonObject> {
  const tooLarge = new HttpError(413, `Request body is too large (limit ${maxBytes} bytes).`);
  const declared = Number(request.headers.get("Content-Length") ?? "0");
  if (Number.isFinite(declared) && declared > maxBytes) throw tooLarge;

  // Content-Length can be absent or wrong, so count what actually arrives.
  const chunks: Uint8Array[] = [];
  let total = 0;
  if (request.body !== null) {
    const reader = request.body.getReader();
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.length;
      if (total > maxBytes) {
        await reader.cancel();
        throw tooLarge;
      }
      chunks.push(value);
    }
  }
  const bytes = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.length;
  }
  const text = new TextDecoder().decode(bytes).trim();
  if (text === "") return {};
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    throw new HttpError(400, "Request body is not valid JSON.");
  }
  if (!isObject(parsed)) throw new HttpError(400, "Request body must be a JSON object.");
  return parsed;
}

// ---- outbound requests -------------------------------------------------------------

export const OUTBOUND_TIMEOUT_MS = 10_000;

/** Thrown instead of making a request the invocation has no budget left for. */
export class BudgetExceeded extends Error {
  constructor() {
    super("outbound request budget for this run is used up");
  }
}

/**
 * Counts outbound requests against a ceiling.
 *
 * A Worker invocation may only make so many subrequests (50 on the free
 * plan). Past that, every `fetch` throws, which in a cron run would fail
 * every remaining user. Counting lets the run stop cleanly while it still
 * has room and pick the rest up next time.
 */
export class FetchBudget {
  used = 0;

  constructor(readonly limit: number = Number.POSITIVE_INFINITY) {}

  get remaining(): number {
    return this.limit - this.used;
  }
}

export type OutboundFetch = (url: string, init?: RequestInit) => Promise<Response>;

/**
 * A `fetch` for talking to other services: counted against `budget`, with
 * a timeout, and never following redirects unless the caller asks. A
 * redirect from a server the user named (an ntfy host, a push endpoint)
 * must not be able to steer the request somewhere else.
 */
export function outboundFetch(budget: FetchBudget = new FetchBudget()): OutboundFetch {
  return async (url, init = {}) => {
    if (budget.remaining <= 0) throw new BudgetExceeded();
    budget.used += 1;
    // Looked up at call time, so tests can replace the global.
    return globalThis.fetch(url, {
      redirect: "manual",
      signal: AbortSignal.timeout(OUTBOUND_TIMEOUT_MS),
      ...init,
    });
  };
}

/** One line for logs and error messages; never includes the URL, which may carry a key. */
export function describeFetchError(error: unknown): string {
  if (error instanceof BudgetExceeded) return error.message;
  if (error instanceof Error) {
    return error.name === "TimeoutError" || error.name === "AbortError" ? "timed out" : error.name;
  }
  return "request failed";
}

/**
 * An unexpected error, reduced to something that can go in a log: its
 * name and message with anything that looks like a URL or an email
 * address taken out, since either can carry a key, a token or a person.
 */
export function safeErrorText(error: unknown): string {
  if (!(error instanceof Error)) return "unknown error";
  const message = error.message
    .replace(/[a-z][a-z0-9+.-]*:\/\/\S+/gi, "[url]")
    .replace(/[^\s@<>"]+@[^\s@<>"]+/g, "[address]")
    .slice(0, 200);
  return message === "" ? error.name : `${error.name}: ${message}`;
}

// ---- outbound URL checks -----------------------------------------------------------

const IPV4_LIKE = /^(?:0x[0-9a-f]+|\d+)(?:\.(?:0x[0-9a-f]+|\d+)){0,3}$/i;

/**
 * Check a URL a user supplied before the Worker will send anything to it.
 *
 * The Worker must not be usable to poke at things that aren't public web
 * services, so this allows only `https://` on the default port to a real
 * DNS name: no IP literals (in any of the spellings a URL parser accepts),
 * no `localhost`, no single-label or internal-only names, no credentials.
 * Returns the parsed URL, or throws an Error whose message says what's wrong.
 */
export function assertPublicHttpsUrl(value: unknown, what: string, maxLength = 2048): URL {
  if (typeof value !== "string" || value === "") throw new Error(`${what}: must be an https:// URL`);
  if (value.length > maxLength) throw new Error(`${what}: is too long`);
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    throw new Error(`${what}: must be an https:// URL`);
  }
  if (url.protocol !== "https:") throw new Error(`${what}: must be an https:// URL`);
  if (url.username !== "" || url.password !== "") {
    throw new Error(`${what}: must not contain a username or password`);
  }
  if (url.port !== "") throw new Error(`${what}: must use the default https port`);
  const host = url.hostname.toLowerCase().replace(/\.$/, "");
  const internalSuffixes = [".localhost", ".local", ".internal", ".lan", ".home", ".arpa", ".test", ".invalid"];
  if (
    host.startsWith("[") || // IPv6 literal
    IPV4_LIKE.test(host) ||
    !host.includes(".") ||
    host === "localhost" ||
    internalSuffixes.some((suffix) => host.endsWith(suffix))
  ) {
    throw new Error(`${what}: must be a public host name`);
  }
  return url;
}
