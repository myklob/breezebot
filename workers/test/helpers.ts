/**
 * Shared test plumbing: a clean database for each test, a `fetch` that
 * refuses anything not explicitly mocked (so no test can reach the real
 * network), and shortcuts for calling the API Worker.
 */
import { env } from "cloudflare:workers";
import { vi } from "vitest";

import { handleRequest } from "../api/src/router";
import { forgetSigningKeys } from "../lib/auth";
import { b64urlEncode } from "../lib/crypto";
import type { Env } from "../lib/env";

/** What `wrangler dev` serves on: loopback, plain http. */
export const LOCAL = "http://localhost:8787";

const TABLES = [
  "decisions", "push_subscriptions", "user_state", "preferences", "link_requests",
  "magic_links", "sessions", "identities", "users", "rate_limits",
];

/** Empty every table and the cache, and forget cached signing keys. */
export async function resetData(): Promise<void> {
  await env.DB.batch(TABLES.map((table) => env.DB.prepare(`DELETE FROM ${table}`)));
  const { keys } = await env.CACHE.list();
  await Promise.all(keys.map((key) => env.CACHE.delete(key.name)));
  forgetSigningKeys();
}

/** The test bindings, with settings layered on top. */
export function testEnv(overrides: Partial<Env> = {}): Env {
  return { ...env, DEV_MAGIC_LINKS: "true", ...overrides };
}

// ---- outbound requests ----------------------------------------------------------------

export interface OutboundCall {
  url: string;
  method: string;
  headers: Headers;
  body: Uint8Array;
}

type Responder = (call: OutboundCall) => Response | Promise<Response>;

/**
 * Replace `fetch` for the test. `routes` maps a URL prefix to what
 * answers it; a request that matches nothing throws, which is what keeps
 * the suite off the real network. Returns the calls made, in order.
 */
export function mockOutbound(routes: Record<string, Responder | Response | object>): OutboundCall[] {
  const calls: OutboundCall[] = [];
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const request = new Request(input as RequestInfo, init);
    const call: OutboundCall = {
      url: request.url,
      method: request.method,
      headers: request.headers,
      body: new Uint8Array(await request.arrayBuffer()),
    };
    // Longest prefix first, so a specific route beats a general one.
    const prefix = Object.keys(routes)
      .filter((candidate) => call.url.startsWith(candidate))
      .sort((a, b) => b.length - a.length)[0];
    if (prefix === undefined) throw new Error(`unmocked outbound request to ${new URL(call.url).host}`);
    calls.push(call);
    const answer = routes[prefix];
    if (typeof answer === "function") return (answer as Responder)(call);
    if (answer instanceof Response) return answer.clone();
    return Response.json(answer);
  });
  return calls;
}

// ---- weather fixtures ------------------------------------------------------------------

export const DENVER = { latitude: 39.7392, longitude: -104.9903, timezone: "America/Denver" };
const GRID = "https://api.weather.gov/gridpoints/BOU/62,60";

export function nwsPoint(timeZone = DENVER.timezone): object {
  return { properties: { forecastHourly: `${GRID}/forecast/hourly`, forecastGridData: GRID, timeZone } };
}

/** An NWS hourly forecast: one period per temperature, starting at `startEpoch`. */
export function nwsHourly(startEpoch: number, temps: number[], extra: object = {}): object {
  const iso = (epoch: number): string => new Date(epoch * 1000).toISOString().replace(".000Z", "+00:00");
  return {
    properties: {
      periods: temps.map((temperature, i) => ({
        startTime: iso(startEpoch + i * 3600),
        endTime: iso(startEpoch + (i + 1) * 3600),
        temperature,
        temperatureUnit: "F",
        windSpeed: "5 mph",
        windDirection: "NW",
        probabilityOfPrecipitation: { value: 0 },
        dewpoint: { unitCode: "wmoUnit:degC", value: 5 },
        ...extra,
      })),
    },
  };
}

/** Mock routes for a forecast at Denver. */
export function weatherRoutes(startEpoch: number, temps: number[]): Record<string, object> {
  return {
    "https://api.weather.gov/points/": nwsPoint(),
    [`${GRID}/forecast/hourly`]: nwsHourly(startEpoch, temps),
  };
}

/** A summer night that cools off, then a hot day: 24 hours from 21:00. */
export const COOL_NIGHT = [
  64, 62, 60, 58, 57, 56, 56, 57, 58, 62, 66, 70, 74, 78, 82, 85, 87, 88, 87, 85, 82, 78, 72, 68,
];

// ---- calling the API -------------------------------------------------------------------

export interface CallOptions {
  body?: unknown;
  cookie?: string;
  origin?: string;
  env?: Env;
  headers?: Record<string, string>;
  base?: string;
}

/** Make one request to the API Worker, the way the web app does. */
export async function api(method: string, path: string, options: CallOptions = {}): Promise<Response> {
  const headers = new Headers(options.headers);
  let body: string | undefined;
  if (method !== "GET" && method !== "OPTIONS") {
    if (!headers.has("Content-Type")) headers.set("Content-Type", "application/json");
    body = typeof options.body === "string" ? options.body : JSON.stringify(options.body ?? {});
  }
  if (options.cookie) headers.set("Cookie", options.cookie);
  if (options.origin) headers.set("Origin", options.origin);
  const request = new Request((options.base ?? LOCAL) + path, { method, headers, body });
  return handleRequest(request, options.env ?? testEnv());
}

/** Every Set-Cookie header on a response. */
export function setCookies(response: Response): string[] {
  // The runtime has getSetCookie(); the type definitions in use don't list it.
  return (response.headers as unknown as { getSetCookie(): string[] }).getSetCookie();
}

/** The `bb_session=…` pair a response set, ready to send back as a Cookie header. */
export function sessionCookieOf(response: Response): string | null {
  for (const cookie of setCookies(response)) {
    if (cookie.startsWith("bb_session=")) return cookie.split(";")[0] as string;
  }
  return null;
}

export async function magicToken(email: string, options: CallOptions = {}): Promise<string> {
  const sent = await api("POST", "/auth/magic-link/send", { ...options, body: { email } });
  const { dev_link: link } = (await sent.json()) as { dev_link: string };
  return new URL(link).searchParams.get("magic_token") as string;
}

/** Sign in with a development magic link. Returns the session cookie and the user. */
export async function signIn(
  email = "sam@example.com",
  options: CallOptions = {},
): Promise<{ cookie: string; user: { id: string; email: string; methods: string[] } }> {
  const token = await magicToken(email, options);
  const verified = await api("POST", "/auth/magic-link/verify", { ...options, body: { token } });
  const { user } = (await verified.json()) as { user: { id: string; email: string; methods: string[] } };
  return { cookie: sessionCookieOf(verified) as string, user };
}

// ---- web push fixtures -----------------------------------------------------------------

/** A fresh VAPID key pair in the form the Worker's settings take. */
export async function vapidSettings(): Promise<Pick<Env, "VAPID_PUBLIC_KEY" | "VAPID_PRIVATE_KEY" | "VAPID_SUBJECT">> {
  const pair = (await crypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, true, [
    "sign",
    "verify",
  ])) as CryptoKeyPair;
  const publicPoint = new Uint8Array((await crypto.subtle.exportKey("raw", pair.publicKey)) as ArrayBuffer);
  const jwk = (await crypto.subtle.exportKey("jwk", pair.privateKey)) as JsonWebKey;
  return {
    VAPID_PUBLIC_KEY: b64urlEncode(publicPoint),
    VAPID_PRIVATE_KEY: jwk.d as string,
    VAPID_SUBJECT: "mailto:ops@example.com",
  };
}

/** A browser subscription: the user-agent key and secret from RFC 8291's example. */
export function pushSubscription(endpoint = "https://push.example.com/send/abc123"): object {
  return {
    endpoint,
    expirationTime: null,
    keys: {
      p256dh: "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4",
      auth: "BTBZMqHH6r4Tts7J_aSIgg",
    },
  };
}
