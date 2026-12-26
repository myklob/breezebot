/**
 * Request plumbing: find the route, apply the cross-origin rules, load the
 * session, and turn whatever the handler does into a response.
 *
 * Cross-site request forgery is stopped two ways, both required for every
 * request that changes something:
 *
 *   - The body must be `Content-Type: application/json`. A page on another
 *     site can make a browser POST a form here with the user's cookie
 *     attached, but it can't send that content type without the browser
 *     asking permission first (a CORS preflight), which only allowed
 *     origins get.
 *   - If the browser says where the request came from (`Origin`), that has
 *     to be this Worker's own origin or one listed in ALLOWED_ORIGINS.
 */
import { ValidationError } from "../../engine/models";
import { makeCtx } from "../../lib/context";
import { allowedOrigins, isInsecure, type Env } from "../../lib/env";
import { HttpError, json, readJsonObject, safeErrorText, type JsonObject } from "../../lib/http";
import { readSession, SESSION_COOKIE, sessionCookie } from "../../lib/sessions";
import { ROUTES } from "./handlers";
import type { RequestContext, Route } from "./types";

const STATE_CHANGING = new Set(["POST", "PUT", "PATCH", "DELETE"]);

/** path → method → route, with each `/api/x` also filed under `/x`. */
const table = new Map<string, Map<string, Route>>();
for (const route of ROUTES) {
  const paths = route.path.startsWith("/api/") ? [route.path, route.path.slice("/api".length)] : [route.path];
  for (const path of paths) {
    if (!table.has(path)) table.set(path, new Map());
    (table.get(path) as Map<string, Route>).set(route.method, route);
  }
}

function normalisePath(pathname: string): string {
  const trimmed = pathname.replace(/\/+$/, "");
  return trimmed === "" ? "/" : trimmed;
}

function isJsonBody(request: Request): boolean {
  const type = (request.headers.get("Content-Type") ?? "").split(";")[0] ?? "";
  return type.trim().toLowerCase() === "application/json";
}

function sentSessionCookie(request: Request): boolean {
  return (request.headers.get("Cookie") ?? "").includes(`${SESSION_COOKIE}=`);
}

function errorResponse(error: unknown): Response {
  if (error instanceof HttpError) return json(error.body(), error.status);
  // The engine's validators explain themselves in words fit for the app.
  if (error instanceof ValidationError) return json({ detail: error.message }, 422);
  console.error(`request failed: ${safeErrorText(error)}`);
  return json({ detail: "Something went wrong on our side. Please try again." }, 500);
}

/** Anything that isn't an API route: the web app, if this Worker serves it. */
async function notAnApiRoute(request: Request, env: Env): Promise<Response> {
  if (env.ASSETS && (request.method === "GET" || request.method === "HEAD")) {
    return env.ASSETS.fetch(request);
  }
  return json({ detail: "Not found." }, 404);
}

export async function handleRequest(request: Request, env: Env): Promise<Response> {
  const url = new URL(request.url);
  const methods = table.get(normalisePath(url.pathname));
  if (methods === undefined) return notAnApiRoute(request, env);

  // Browsers attach Origin to every cross-origin request and to every
  // same-origin one that isn't a plain GET. No Origin means a same-origin
  // GET or something that isn't a browser, and neither is forgeable.
  const origin = request.headers.get("Origin");
  const sameOrigin = origin === null || origin === url.origin;
  const trusted = sameOrigin || allowedOrigins(env).includes(origin as string);

  // Never `*`: the allowed origin is echoed back, with credentials, only
  // when it is on the list.
  const cors: Record<string, string> = { Vary: "Origin" };
  if (!sameOrigin && trusted) {
    cors["Access-Control-Allow-Origin"] = origin as string;
    cors["Access-Control-Allow-Credentials"] = "true";
  }
  const allow = [...methods.keys(), "OPTIONS"].join(", ");

  if (request.method === "OPTIONS") {
    if (!trusted) {
      return json({ error: "origin_not_allowed", detail: "This origin may not call the API." }, 403, cors);
    }
    return new Response(null, {
      status: 204,
      headers: {
        ...cors,
        Allow: allow,
        "Access-Control-Allow-Methods": allow,
        "Access-Control-Allow-Headers": "Content-Type",
        "Access-Control-Max-Age": "86400",
      },
    });
  }

  const route = methods.get(request.method);
  if (route === undefined) {
    return json({ detail: "Method not allowed." }, 405, { ...cors, Allow: allow });
  }

  const cookies: string[] = [];
  let response: Response;
  try {
    if (STATE_CHANGING.has(request.method)) {
      if (!isJsonBody(request)) {
        throw new HttpError(
          415,
          "Requests that change something must be sent as JSON (Content-Type: application/json).",
          "unsupported_media_type",
        );
      }
      if (!trusted) {
        throw new HttpError(403, "This origin may not call the API.", "origin_not_allowed");
      }
      // Refused before the handler runs, so a sign-in link isn't used up.
      if (isInsecure(url)) {
        throw new HttpError(403, `Open https://${url.host} instead: this page isn't secure.`, "https_required");
      }
    }
    const now = Math.floor(Date.now() / 1000);
    const session = await readSession(env.DB, request, now);
    if (session?.renewedToken) cookies.push(sessionCookie(env, url, session.renewedToken));
    if (route.auth === "required" && session === null) {
      // A cookie that no longer works is only clutter; take it back.
      if (sentSessionCookie(request)) cookies.push(sessionCookie(env, url, null));
      throw new HttpError(401, "Sign in to continue.", "unauthenticated");
    }
    let body: Promise<JsonObject> | null = null;
    const rc: RequestContext = {
      request,
      url,
      env,
      ctx: makeCtx(env),
      now,
      session,
      // Set by Cloudflare at the edge; a client can't supply its own.
      ip: request.headers.get("CF-Connecting-IP") ?? "unknown",
      cookies,
      body: () => (body ??= readJsonObject(request)),
    };
    const result = await route.handler(rc);
    response = result instanceof Response ? result : json(result);
  } catch (error) {
    response = errorResponse(error);
  }

  const headers = new Headers(response.headers);
  for (const [name, value] of Object.entries(cors)) headers.set(name, value);
  for (const cookie of cookies) headers.append("Set-Cookie", cookie);
  return new Response(response.body, { status: response.status, headers });
}
