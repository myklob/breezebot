/**
 * What a route handler is given, and what it hands back.
 */
import type { Ctx } from "../../lib/context";
import type { Env } from "../../lib/env";
import type { JsonObject } from "../../lib/http";
import type { Session } from "../../lib/sessions";

export interface RequestContext {
  request: Request;
  url: URL;
  env: Env;
  ctx: Ctx;
  /** Seconds since the epoch, read once so one request has one "now". */
  now: number;
  /** Who is signed in. Null only on routes that don't require it. */
  session: Session | null;
  /** The caller's network address, for rate limits. */
  ip: string;
  /** Set-Cookie values to send with the response. */
  cookies: string[];
  /** The JSON body, read (and size-checked) on first use. */
  body(): Promise<JsonObject>;
}

export type Handler = (rc: RequestContext) => Promise<JsonObject | Response>;

export interface Route {
  method: "GET" | "POST" | "PUT" | "DELETE";
  /** `/api/...` routes are also answered without the `/api` prefix. */
  path: string;
  /** "required" answers 401 without a session. */
  auth: "required" | "optional";
  handler: Handler;
}
