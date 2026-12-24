/**
 * Sessions: a random token in an HTTP-only cookie, with only its SHA-256
 * kept in D1.
 *
 * Hand-rolled on purpose. It is thirty lines of logic, and the library the
 * plan named for it has been retired by its author.
 */
import { looksLikeToken, randomToken, sha256Hex } from "./crypto";
import { deleteSession, extendSession, getSession, insertSession, type User } from "./db";
import { isLoopbackHost, type Env } from "./env";

export const SESSION_COOKIE = "bb_session";
export const SESSION_LIFETIME_S = 30 * 24 * 60 * 60;
// Renew once less than this much is left. Renewing on every request would
// turn every read into a database write.
const RENEW_BELOW_S = SESSION_LIFETIME_S / 2;

export interface Session {
  user: User;
  tokenHash: string;
  /** Set when the session was just extended: the cookie needs re-sending. */
  renewedToken: string | null;
}

function readCookie(request: Request, name: string): string | null {
  for (const part of (request.headers.get("Cookie") ?? "").split(";")) {
    const eq = part.indexOf("=");
    if (eq > 0 && part.slice(0, eq).trim() === name) return part.slice(eq + 1).trim();
  }
  return null;
}

/**
 * The Set-Cookie value for a session token (or, with `token` null, the one
 * that clears it).
 *
 * `Secure` is always set except on plain-http loopback, which is what
 * `wrangler dev` serves. `SameSite=None` is for an app on a different
 * site from the API; browsers only accept it together with `Secure`, so
 * over plain http it falls back to `Lax`.
 */
export function sessionCookie(env: Env, requestUrl: URL, token: string | null): string {
  const insecureDev = requestUrl.protocol === "http:" && isLoopbackHost(requestUrl.hostname);
  const wanted = (env.COOKIE_SAMESITE ?? "").trim().toLowerCase();
  let sameSite = wanted === "none" ? "None" : wanted === "strict" ? "Strict" : "Lax";
  if (sameSite === "None" && insecureDev) sameSite = "Lax";
  const parts = [
    `${SESSION_COOKIE}=${token ?? ""}`,
    "Path=/",
    "HttpOnly",
    `SameSite=${sameSite}`,
    `Max-Age=${token === null ? 0 : SESSION_LIFETIME_S}`,
  ];
  if (!insecureDev) parts.push("Secure");
  return parts.join("; ");
}

/** Start a session for `userId`. Returns the token to put in the cookie. */
export async function createSession(db: D1Database, userId: string, nowEpoch: number): Promise<string> {
  const token = randomToken();
  await insertSession(db, await sha256Hex(token), userId, nowEpoch, nowEpoch + SESSION_LIFETIME_S);
  return token;
}

/** The session this request carries, if it is valid. Extends it when it is
 * more than half used. */
export async function readSession(db: D1Database, request: Request, nowEpoch: number): Promise<Session | null> {
  const token = readCookie(request, SESSION_COOKIE);
  if (!looksLikeToken(token)) return null;
  const tokenHash = await sha256Hex(token);
  const row = await getSession(db, tokenHash, nowEpoch);
  if (row === null) return null;
  let renewedToken: string | null = null;
  if (row.expires_at - nowEpoch < RENEW_BELOW_S) {
    await extendSession(db, tokenHash, nowEpoch + SESSION_LIFETIME_S);
    renewedToken = token;
  }
  return { user: { id: row.id, email: row.email, name: row.name }, tokenHash, renewedToken };
}

/** End the session this request carries, if any. */
export async function endSession(db: D1Database, request: Request): Promise<void> {
  const token = readCookie(request, SESSION_COOKIE);
  if (looksLikeToken(token)) await deleteSession(db, await sha256Hex(token));
}
