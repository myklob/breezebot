/**
 * Signing in and staying signed in: magic links, Google and Apple ID
 * tokens (signed here with throwaway keys and served from a mocked key
 * endpoint), account linking, session cookies, and the cross-origin rules.
 */
import { env } from "cloudflare:workers";
import { exportJWK, generateKeyPair, SignJWT } from "jose";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { forgetSigningKeys } from "../lib/auth";
import { sha256Hex } from "../lib/crypto";
import { appUrl } from "../lib/env";
import {
  api,
  COOL_NIGHT,
  LOCAL,
  magicToken,
  mockOutbound,
  resetData,
  sessionCookieOf,
  setCookies,
  signIn,
  testEnv,
  weatherRoutes,
} from "./helpers";

const GOOGLE_CLIENT = "test-client.apps.googleusercontent.com";
const APPLE_CLIENT = "com.example.breezebot.web";
const GOOGLE_KEYS = "https://www.googleapis.com/oauth2/v3/certs";
const APPLE_KEYS = "https://appleid.apple.com/auth/keys";
const DAY = 86400;

let signingKey: CryptoKey;
let jwks: object;
let strangerKey: CryptoKey;

beforeAll(async () => {
  const pair = await generateKeyPair("RS256", { extractable: true });
  signingKey = pair.privateKey as CryptoKey;
  jwks = { keys: [{ ...(await exportJWK(pair.publicKey)), kid: "test-key", alg: "RS256", use: "sig" }] };
  strangerKey = (await generateKeyPair("RS256", { extractable: true })).privateKey as CryptoKey;
});

beforeEach(async () => {
  await resetData();
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

interface Claims {
  iss?: string;
  aud?: string;
  sub?: string;
  expiresIn?: string;
  key?: CryptoKey;
  [claim: string]: unknown;
}

async function idToken(claims: Claims): Promise<string> {
  const { iss, aud, sub, expiresIn, key, ...rest } = claims;
  return new SignJWT(rest)
    .setProtectedHeader({ alg: "RS256", kid: "test-key" })
    .setIssuer(iss ?? "https://accounts.google.com")
    .setAudience(aud ?? GOOGLE_CLIENT)
    .setSubject(sub ?? "google-user-1")
    .setIssuedAt()
    .setExpirationTime(expiresIn ?? "5m")
    .sign(key ?? signingKey);
}

const googleEnv = () => testEnv({ GOOGLE_CLIENT_ID: GOOGLE_CLIENT, APPLE_CLIENT_ID: APPLE_CLIENT });

function google(credential: string, cookie?: string): Promise<Response> {
  return api("POST", "/auth/google", { body: { credential }, env: googleEnv(), cookie });
}

describe("GET /api/session", () => {
  it("describes a signed-out visitor and only the sign-in methods that are set up", async () => {
    const bare = await (await api("GET", "/api/session", { env: testEnv({ DEV_MAGIC_LINKS: "" }) })).json();
    expect(bare).toMatchObject({
      mode: "hosted", authenticated: false, user: null, version: "0.2.0",
      auth: { methods: [], google_client_id: null, apple_client_id: null },
    });

    const full = await api("GET", "/api/session", {
      env: testEnv({
        DEV_MAGIC_LINKS: "", GOOGLE_CLIENT_ID: GOOGLE_CLIENT, APPLE_CLIENT_ID: APPLE_CLIENT,
        RESEND_API_KEY: "re_test", EMAIL_FROM: "BreezeBot <hello@example.com>",
      }),
    });
    expect(((await full.json()) as any).auth).toEqual({
      methods: ["google", "apple", "magic_link"],
      google_client_id: GOOGLE_CLIENT,
      apple_client_id: APPLE_CLIENT,
    });
  });

  it("needs both the Resend key and a sender before offering magic links", async () => {
    const res = await api("GET", "/api/session", { env: testEnv({ DEV_MAGIC_LINKS: "", RESEND_API_KEY: "re_test" }) });
    expect(((await res.json()) as any).auth.methods).toEqual([]);
  });

  it("answers 401 with a stable code on protected routes", async () => {
    for (const path of ["/api/status", "/api/preferences", "/api/history", "/status"]) {
      const res = await api("GET", path);
      expect(res.status).toBe(401);
      expect(await res.json()).toMatchObject({ error: "unauthenticated", detail: expect.any(String) });
    }
  });
});

describe("magic links", () => {
  it("signs a new address in, sets an HTTP-only cookie, and reports the session", async () => {
    const token = await magicToken("sam@example.com");
    expect(token).toMatch(/^[A-Za-z0-9_-]{43}$/);

    const verified = await api("POST", "/auth/magic-link/verify", { body: { token } });
    expect(verified.status).toBe(200);
    const body = (await verified.json()) as any;
    expect(body).toMatchObject({
      ok: true, needs_onboarding: true,
      user: { email: "sam@example.com", name: null, methods: ["magic_link"] },
    });
    const setCookie = setCookies(verified)[0] as string;
    expect(setCookie).toMatch(/^bb_session=[A-Za-z0-9_-]{43}; Path=\/; HttpOnly; SameSite=Lax; Max-Age=2592000$/);

    const session = await api("GET", "/api/session", { cookie: sessionCookieOf(verified) as string });
    expect(await session.json()).toMatchObject({
      authenticated: true, needs_onboarding: true, user: { id: body.user.id, email: "sam@example.com" },
    });
  });

  it("marks the cookie Secure everywhere except plain-http loopback", async () => {
    const base = "https://app.example.com";
    const options = {
      base,
      env: testEnv({ DEV_MAGIC_LINKS: "", RESEND_API_KEY: "re_test", EMAIL_FROM: "hello@example.com" }),
    };
    const calls = mockOutbound({ "https://api.resend.com/emails": { id: "email_1" } });
    await api("POST", "/auth/magic-link/send", { ...options, body: { email: "sam@example.com" } });
    const sentText = JSON.parse(new TextDecoder().decode(calls[0]?.body)).text as string;
    const token = new URL(sentText.match(/https:\/\/\S+/)?.[0] as string).searchParams.get("magic_token");

    const verified = await api("POST", "/auth/magic-link/verify", { ...options, body: { token } });
    expect(setCookies(verified)[0]).toMatch(/; Secure$/);

    const crossSite = await api("POST", "/auth/magic-link/verify", {
      base,
      body: { token: await magicToken("sam@example.com") },
      env: testEnv({ COOKIE_SAMESITE: "None" }),
    });
    expect(setCookies(crossSite)[0]).toContain("SameSite=None; Max-Age=2592000; Secure");
  });

  it("works exactly once", async () => {
    const token = await magicToken("sam@example.com");
    expect((await api("POST", "/auth/magic-link/verify", { body: { token } })).status).toBe(200);
    const again = await api("POST", "/auth/magic-link/verify", { body: { token } });
    expect(again.status).toBe(400);
    expect(await again.json()).toMatchObject({ error: "invalid_token" });
    expect(setCookies(again)).toEqual([]);
  });

  it("lets only one of two simultaneous uses through", async () => {
    const token = await magicToken("sam@example.com");
    const results = await Promise.all([
      api("POST", "/auth/magic-link/verify", { body: { token } }),
      api("POST", "/auth/magic-link/verify", { body: { token } }),
    ]);
    expect(results.map((r) => r.status).sort()).toEqual([200, 400]);
  });

  it("expires after 24 hours", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-07-14T12:00:00Z"));
    const fresh = await magicToken("sam@example.com");
    const stale = await magicToken("alex@example.com");
    vi.setSystemTime(new Date("2026-07-15T11:59:00Z"));
    expect((await api("POST", "/auth/magic-link/verify", { body: { token: fresh } })).status).toBe(200);
    vi.setSystemTime(new Date("2026-07-15T12:00:01Z"));
    expect((await api("POST", "/auth/magic-link/verify", { body: { token: stale } })).status).toBe(400);
  });

  it("refuses tokens that are malformed, unknown or missing", async () => {
    for (const token of [undefined, "", "nope", "A".repeat(43), 42, { $ne: null }]) {
      const res = await api("POST", "/auth/magic-link/verify", { body: { token } });
      expect(res.status).toBe(400);
    }
  });

  it("stores only a hash of the token", async () => {
    const token = await magicToken("sam@example.com");
    const rows = await env.DB.prepare("SELECT token_hash FROM magic_links").all<{ token_hash: string }>();
    expect(rows.results.map((row) => row.token_hash)).toEqual([await sha256Hex(token)]);
  });

  it("signs an existing account in rather than making a second one", async () => {
    const first = await signIn("sam@example.com");
    const second = await signIn("  Sam@Example.COM ");
    expect(second.user.id).toBe(first.user.id);
    expect((await env.DB.prepare("SELECT COUNT(*) AS n FROM users").first<{ n: number }>())?.n).toBe(1);
  });

  it("emails the link through Resend and answers the same for known and unknown addresses", async () => {
    await signIn("known@example.com");
    const calls = mockOutbound({ "https://api.resend.com/emails": { id: "email_1" } });
    const mail = testEnv({
      DEV_MAGIC_LINKS: "", RESEND_API_KEY: "re_test_key", EMAIL_FROM: "BreezeBot <hello@example.com>",
      APP_URL: "https://app.example.com/",
    });
    const bodies = [];
    for (const email of ["known@example.com", "stranger@example.com"]) {
      const res = await api("POST", "/auth/magic-link/send", { body: { email }, env: mail, base: "https://api.example.com" });
      expect(res.status).toBe(200);
      bodies.push(await res.text());
    }
    expect(bodies).toEqual(['{"ok":true}', '{"ok":true}']);

    expect(calls).toHaveLength(2);
    expect(calls[0]?.headers.get("Authorization")).toBe("Bearer re_test_key");
    const message = JSON.parse(new TextDecoder().decode(calls[0]?.body));
    expect(message).toMatchObject({ from: "BreezeBot <hello@example.com>", to: ["known@example.com"] });
    // The link goes to the configured app, never to anything in the request.
    expect(message.text).toMatch(/https:\/\/app\.example\.com\/\?magic_token=[A-Za-z0-9_-]{43}\n/);
  });

  it("never hands out a link when the request did not arrive on loopback", async () => {
    const res = await api("POST", "/auth/magic-link/send", {
      body: { email: "sam@example.com" },
      base: "https://api.example.com",
      env: testEnv({ DEV_MAGIC_LINKS: "true" }),
    });
    expect(res.status).toBe(400);
    expect(await res.json()).toMatchObject({ error: "method_unavailable" });
  });

  it("refuses a malformed address, and says so when the mail service fails", async () => {
    expect((await api("POST", "/auth/magic-link/send", { body: { email: "not-an-address" } })).status).toBe(422);
    mockOutbound({ "https://api.resend.com/emails": () => new Response("no", { status: 500 }) });
    const res = await api("POST", "/auth/magic-link/send", {
      body: { email: "sam@example.com" },
      env: testEnv({ DEV_MAGIC_LINKS: "", RESEND_API_KEY: "re_test", EMAIL_FROM: "hello@example.com" }),
    });
    expect(res.status).toBe(502);
    expect(JSON.stringify(await res.json())).not.toContain("sam@example.com");
  });

  it("limits how many links one address can be sent", async () => {
    for (let i = 0; i < 5; i++) {
      expect((await api("POST", "/auth/magic-link/send", { body: { email: "sam@example.com" } })).status).toBe(200);
    }
    const sixth = await api("POST", "/auth/magic-link/send", { body: { email: "sam@example.com" } });
    expect(sixth.status).toBe(429);
    expect(await sixth.json()).toMatchObject({ error: "rate_limited" });
    // Someone else's address is unaffected.
    expect((await api("POST", "/auth/magic-link/send", { body: { email: "alex@example.com" } })).status).toBe(200);
  });

  /** Ask for a link from a given internet address. */
  const sendFrom = async (ip: string, email: string, settings = testEnv()): Promise<number> =>
    (await api("POST", "/auth/magic-link/send", { body: { email }, headers: { "CF-Connecting-IP": ip }, env: settings })).status;

  it("does not let a stranger use up someone's sign-in emails", async () => {
    for (let i = 0; i < 9; i++) expect(await sendFrom("203.0.113.9", "sam@example.com")).toBe(i < 5 ? 200 : 429);
    expect(await sendFrom("198.51.100.7", "sam@example.com")).toBe(200);
    // There is still a ceiling on what anyone can make us send to one address.
    const statuses = [];
    for (let i = 0; i < 12; i++) statuses.push(await sendFrom(`192.0.2.${i}`, "sam@example.com"));
    expect(statuses.filter((status) => status === 200)).toHaveLength(9); // 5 + 1 + 9 = 15
  });

  it("counts a whole IPv6 connection as one caller", async () => {
    const statuses = [];
    for (let i = 0; i < 25; i++) statuses.push(await sendFrom(`2001:db8:1:2::${i.toString(16)}`, `person${i}@example.com`));
    expect(statuses.filter((status) => status === 200)).toHaveLength(20);
    expect(await sendFrom("2001:db8:1:3::1", "sam@example.com")).toBe(200);
  });

  it("does not count emails the mail service failed to send against the address", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const mail = testEnv({ DEV_MAGIC_LINKS: "", RESEND_API_KEY: "re_test", EMAIL_FROM: "hello@example.com" });
    let down = true;
    mockOutbound({ "https://api.resend.com/emails": () => (down ? new Response("no", { status: 500 }) : Response.json({ id: "e" })) });
    for (let i = 0; i < 8; i++) expect(await sendFrom("198.51.100.7", "sam@example.com", mail)).toBe(502);
    down = false;
    for (let i = 0; i < 6; i++) expect(await sendFrom("198.51.100.7", "sam@example.com", mail)).toBe(i < 5 ? 200 : 429);
    // The caller is still limited, or a failing mail service could be called without end.
    down = true;
    const statuses = [];
    for (let i = 0; i < 10; i++) statuses.push(await sendFrom("198.51.100.7", `person${i}@example.com`, mail));
    expect(statuses.filter((status) => status === 502)).toHaveLength(6); // 8 + 6 + 6 = 20
  });

  it("says that a link already sent still works when it won't send another", async () => {
    for (let i = 0; i < 5; i++) await sendFrom("198.51.100.7", "sam@example.com");
    const res = await api("POST", "/auth/magic-link/send", { body: { email: "sam@example.com" }, headers: { "CF-Connecting-IP": "198.51.100.7" } });
    expect(((await res.json()) as any).detail).toContain("check your inbox");
  });

  it("only signs in over https, and links to https, away from a local server", async () => {
    const calls = mockOutbound({ "https://api.resend.com/emails": { id: "email_1" } });
    const mail = testEnv({ DEV_MAGIC_LINKS: "", APP_URL: "", RESEND_API_KEY: "re_test", EMAIL_FROM: "hello@example.com" });
    const plain = { env: mail, base: "http://breezebot.example.com" };
    const refused = await api("POST", "/auth/magic-link/send", { ...plain, body: { email: "sam@example.com" } });
    expect(refused.status).toBe(403);
    expect(await refused.json()).toEqual({
      error: "https_required", detail: "Open https://breezebot.example.com instead: this page isn't secure.",
    });
    expect(calls).toHaveLength(0);

    // A link opened over http is refused without being used up.
    const token = await magicToken("sam@example.com");
    expect((await api("POST", "/auth/magic-link/verify", { ...plain, body: { token } })).status).toBe(403);
    expect((await api("POST", "/auth/magic-link/verify", { body: { token } })).status).toBe(200);

    expect(appUrl(mail, new URL("http://breezebot.example.com/auth/magic-link/send"))).toBe("https://breezebot.example.com");
    expect(appUrl(mail, new URL("http://localhost:8787/x"))).toBe("http://localhost:8787");
  });
});

describe("Google sign-in", () => {
  beforeEach(() => {
    mockOutbound({ [GOOGLE_KEYS]: jwks, [APPLE_KEYS]: jwks });
  });

  it("creates an account from a verified ID token and recognises it next time", async () => {
    const credential = await idToken({ email: "Sam@Example.com", email_verified: true, name: "Sam Rivera" });
    const first = await google(credential);
    expect(first.status).toBe(200);
    const body = (await first.json()) as any;
    expect(body.user).toMatchObject({ email: "sam@example.com", name: "Sam Rivera", methods: ["google"] });
    expect(sessionCookieOf(first)).not.toBeNull();

    const again = await google(await idToken({ email: "sam@example.com", email_verified: true }));
    expect(((await again.json()) as any).user.id).toBe(body.user.id);
  });

  it("accepts either spelling of Google's issuer", async () => {
    const res = await google(await idToken({ iss: "accounts.google.com", email: "sam@example.com", email_verified: true }));
    expect(res.status).toBe(200);
  });

  it("rejects tokens for another app, from another issuer, expired, or signed by someone else", async () => {
    const claims = { email: "sam@example.com", email_verified: true };
    const bad = [
      await idToken({ ...claims, aud: "someone-else.apps.googleusercontent.com" }),
      await idToken({ ...claims, iss: "https://accounts.example.com" }),
      await idToken({ ...claims, expiresIn: "-10m" }),
      await idToken({ ...claims, key: strangerKey }),
      "not.a.token",
      "",
    ];
    for (const credential of bad) {
      const res = await google(credential);
      expect(res.status).toBe(401);
      expect(await res.json()).toMatchObject({ error: "invalid_credential" });
      expect(setCookies(res)).toEqual([]);
    }
    expect((await env.DB.prepare("SELECT COUNT(*) AS n FROM users").first<{ n: number }>())?.n).toBe(0);
  });

  it("says Google can't be reached, not that the sign-in is bad, when its keys can't be read", async () => {
    const credential = await idToken({ email: "sam@example.com", email_verified: true });
    const answers: [string, () => Response][] = [
      ["an error", () => new Response("down", { status: 500 })],
      ["too many requests", () => new Response("slow down", { status: 429 })],
      ["a web page", () => new Response("<!doctype html>", { headers: { "Content-Type": "text/html" } })],
      ["JSON that isn't a key set", () => Response.json({ hello: "world" })],
      ["nothing", () => { throw new TypeError("network"); }],
    ];
    for (const [what, answer] of answers) {
      vi.restoreAllMocks();
      const errors = vi.spyOn(console, "error").mockImplementation(() => {});
      forgetSigningKeys();
      mockOutbound({ [GOOGLE_KEYS]: answer });
      const res = await google(credential);
      expect(res.status, what).toBe(502);
      expect(await res.json(), what).toMatchObject({ error: "provider_unavailable" });
      expect(errors, what).toHaveBeenCalledTimes(1);
    }
  });

  it("requires Google to have verified the address", async () => {
    const res = await google(await idToken({ email: "sam@example.com", email_verified: false }));
    expect(res.status).toBe(403);
    expect(await res.json()).toMatchObject({ error: "email_unverified" });
  });

  it("is refused when no client id is configured", async () => {
    const res = await api("POST", "/auth/google", { body: { credential: "x" } });
    expect(res.status).toBe(400);
    expect(await res.json()).toMatchObject({ error: "method_unavailable" });
  });
});

describe("Apple sign-in", () => {
  beforeEach(() => {
    mockOutbound({ [GOOGLE_KEYS]: jwks, [APPLE_KEYS]: jwks });
  });

  const appleClaims = { iss: "https://appleid.apple.com", aud: APPLE_CLIENT, sub: "apple-user-1" };
  const apple = (body: object) => api("POST", "/auth/apple", { body, env: googleEnv() });

  it("checks the nonce, in raw or hashed form, and keeps the name the app passes on", async () => {
    const nonce = "0f1e2d3c4b5a69788796a5b4c3d2e1f0";
    const raw = await idToken({ ...appleClaims, email: "sam@example.com", email_verified: "true", nonce });
    const first = await apple({ id_token: raw, nonce, name: "Sam Rivera" });
    expect(first.status).toBe(200);
    expect(((await first.json()) as any).user).toMatchObject({
      email: "sam@example.com", name: "Sam Rivera", methods: ["apple"],
    });

    const hashed = await idToken({ ...appleClaims, nonce: await sha256Hex(nonce) });
    expect((await apple({ id_token: hashed, nonce })).status).toBe(200);

    for (const wrong of [await idToken({ ...appleClaims, nonce: "something-else" }), await idToken(appleClaims)]) {
      const res = await apple({ id_token: wrong, nonce });
      expect(res.status).toBe(401);
    }
  });

  it("rejects a token issued for Google", async () => {
    const res = await apple({ id_token: await idToken({ email: "sam@example.com", email_verified: true }) });
    expect(res.status).toBe(401);
  });

  it("needs an email address to create an account", async () => {
    const res = await apple({ id_token: await idToken({ ...appleClaims, sub: "apple-user-2" }) });
    expect(res.status).toBe(400);
    expect(await res.json()).toMatchObject({ error: "email_required" });
  });
});

describe("linking a second sign-in method", () => {
  beforeEach(() => {
    mockOutbound({ [GOOGLE_KEYS]: jwks, [APPLE_KEYS]: jwks });
  });

  async function linkRequired(email: string): Promise<any> {
    const res = await google(await idToken({ email, email_verified: true }));
    expect(res.status).toBe(409);
    expect(setCookies(res)).toEqual([]);
    return res.json();
  }

  it("never merges on a matching email: it asks, then attaches after the old sign-in", async () => {
    const owner = await signIn("sam@example.com");
    const refusal = await linkRequired("sam@example.com");
    expect(refusal).toMatchObject({
      error: "link_required", email: "sam@example.com", existing_methods: ["magic_link"],
      link_token: expect.stringMatching(/^[A-Za-z0-9_-]{43}$/),
    });
    const stored = await env.DB.prepare("SELECT token_hash FROM link_requests").first<{ token_hash: string }>();
    expect(stored?.token_hash).toBe(await sha256Hex(refusal.link_token));

    // Not signed in: nothing happens.
    const anonymous = await api("POST", "/auth/link", { body: { link_token: refusal.link_token } });
    expect(anonymous.status).toBe(401);

    const linked = await api("POST", "/auth/link", { body: { link_token: refusal.link_token }, cookie: owner.cookie });
    expect(linked.status).toBe(200);
    expect(((await linked.json()) as any).user.methods).toEqual(["magic_link", "google"]);

    // Google now signs straight into the same account.
    const direct = await google(await idToken({ email: "sam@example.com", email_verified: true }));
    expect(direct.status).toBe(200);
    expect(((await direct.json()) as any).user.id).toBe(owner.user.id);

    // And the token is spent.
    const reuse = await api("POST", "/auth/link", { body: { link_token: refusal.link_token }, cookie: owner.cookie });
    expect(reuse.status).toBe(400);
    expect(await reuse.json()).toMatchObject({ error: "invalid_link_token" });
  });

  it("only honours a link token for the account it was issued for", async () => {
    await signIn("sam@example.com");
    const other = await signIn("alex@example.com");
    const refusal = await linkRequired("sam@example.com");
    const res = await api("POST", "/auth/link", { body: { link_token: refusal.link_token }, cookie: other.cookie });
    expect(res.status).toBe(400);
    const identities = await env.DB.prepare("SELECT provider FROM identities WHERE user_id = ?1").bind(other.user.id).all();
    expect(identities.results).toEqual([{ provider: "magic_link" }]);
  });

  it("expires link tokens after 15 minutes", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-07-14T12:00:00Z"));
    const owner = await signIn("sam@example.com");
    const refusal = await linkRequired("sam@example.com");
    vi.setSystemTime(new Date("2026-07-14T12:15:01Z"));
    const res = await api("POST", "/auth/link", { body: { link_token: refusal.link_token }, cookie: owner.cookie });
    expect(res.status).toBe(400);
  });
});

describe("sessions", () => {
  it("stores only a hash of the session token", async () => {
    const { cookie } = await signIn();
    const token = cookie.split("=")[1] as string;
    const rows = await env.DB.prepare("SELECT token_hash FROM sessions").all<{ token_hash: string }>();
    expect(rows.results.map((row) => row.token_hash)).toEqual([await sha256Hex(token)]);
  });

  it("renews itself once half used, and not before", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    const start = new Date("2026-07-01T00:00:00Z").getTime();
    vi.setSystemTime(start);
    const { cookie } = await signIn();
    const expiry = async () =>
      (await env.DB.prepare("SELECT expires_at FROM sessions").first<{ expires_at: number }>())?.expires_at;
    expect(await expiry()).toBe(start / 1000 + 30 * DAY);

    vi.setSystemTime(start + 10 * DAY * 1000);
    const early = await api("GET", "/api/session", { cookie });
    expect(setCookies(early)).toEqual([]);
    expect(await expiry()).toBe(start / 1000 + 30 * DAY);

    vi.setSystemTime(start + 16 * DAY * 1000);
    const late = await api("GET", "/api/session", { cookie });
    expect(((await late.json()) as any).authenticated).toBe(true);
    expect(setCookies(late)[0]).toContain(`${cookie}; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000`);
    expect(await expiry()).toBe(start / 1000 + 46 * DAY);
  });

  it("ends after 30 days without use, and the dead cookie is cleared", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    const start = new Date("2026-07-01T00:00:00Z").getTime();
    vi.setSystemTime(start);
    const { cookie } = await signIn();
    vi.setSystemTime(start + 30 * DAY * 1000 + 1000);
    const res = await api("GET", "/api/status", { cookie });
    expect(res.status).toBe(401);
    expect(setCookies(res)[0]).toMatch(/^bb_session=; .*Max-Age=0/);
  });

  it("ignores cookies that are not session tokens", async () => {
    for (const cookie of ["bb_session=", "bb_session=short", `bb_session=${"A".repeat(43)}`, "other=1"]) {
      expect((await api("GET", "/api/status", { cookie })).status).toBe(401);
    }
  });

  it("logs out: the cookie is cleared and the session is gone", async () => {
    const { cookie } = await signIn();
    const out = await api("POST", "/auth/logout", { cookie });
    expect(await out.json()).toEqual({ ok: true });
    expect(setCookies(out)[0]).toMatch(/^bb_session=; Path=\/; HttpOnly; SameSite=Lax; Max-Age=0$/);
    expect((await api("GET", "/api/status", { cookie })).status).toBe(401);
    expect((await env.DB.prepare("SELECT COUNT(*) AS n FROM sessions").first<{ n: number }>())?.n).toBe(0);
    // Logging out twice is not an error.
    expect((await api("POST", "/auth/logout")).status).toBe(200);
  });

  it("logging out forgets this browser's push subscription, and nobody else's", async () => {
    const { cookie, user } = await signIn("sam@example.com");
    const other = await signIn("alex@example.com");
    for (const [id, endpoint] of [[user.id, "laptop"], [user.id, "phone"], [other.user.id, "theirs"]]) {
      await env.DB.prepare(
        "INSERT INTO push_subscriptions (user_id, endpoint, p256dh, auth, created_at) VALUES (?1, ?2, 'p', 'a', 1)",
      ).bind(id, endpoint).run();
    }
    const left = async () =>
      (await env.DB.prepare("SELECT endpoint FROM push_subscriptions ORDER BY id").all<{ endpoint: string }>()).results.map((row) => row.endpoint);

    // Not signed in, or not theirs: nothing to forget.
    expect((await api("POST", "/auth/logout", { body: { endpoint: "laptop" } })).status).toBe(200);
    expect((await api("POST", "/auth/logout", { cookie: other.cookie, body: { endpoint: "laptop" } })).status).toBe(200);
    expect(await left()).toEqual(["laptop", "phone", "theirs"]);

    expect(await (await api("POST", "/auth/logout", { cookie, body: { endpoint: "laptop" } })).json()).toEqual({ ok: true });
    expect(await left()).toEqual(["phone", "theirs"]);
    expect((await api("GET", "/api/status", { cookie })).status).toBe(401);
  });

  it("deletes the account and everything stored for it", async () => {
    const { cookie, user } = await signIn("sam@example.com");
    const keep = await signIn("alex@example.com");
    await api("PUT", "/api/preferences", {
      cookie,
      body: { location: { latitude: 39.74, longitude: -104.99, timezone: "America/Denver" } },
    });
    await env.DB.prepare(
      "INSERT INTO decisions (user_id, ts, ts_epoch, action, title, reason) VALUES (?1, 't', 1, 'open', 'a', 'b')",
    ).bind(user.id).run();
    await env.DB.prepare(
      "INSERT INTO push_subscriptions (user_id, endpoint, p256dh, auth, created_at) VALUES (?1, 'e', 'p', 'a', 1)",
    ).bind(user.id).run();
    await magicToken("sam@example.com"); // An unused link for the same address.
    mockOutbound(weatherRoutes(Math.floor(Date.now() / 3_600_000) * 3600, COOL_NIGHT));
    await api("GET", "/api/status", { cookie });
    // The weather cache remembers the house by its coordinates.
    expect((await env.CACHE.list({ prefix: "pt:" })).keys.map((key) => key.name)).toEqual(["pt:39.74,-104.99"]);

    const res = await api("DELETE", "/api/account", { cookie });
    expect(await res.json()).toEqual({ ok: true });
    expect(setCookies(res)[0]).toContain("Max-Age=0");

    for (const table of ["users", "identities", "sessions", "preferences", "user_state", "decisions", "push_subscriptions"]) {
      const column = table === "users" ? "id" : "user_id";
      const row = await env.DB.prepare(`SELECT COUNT(*) AS n FROM ${table} WHERE ${column} = ?1`).bind(user.id).first<{ n: number }>();
      expect(row?.n, table).toBe(0);
    }
    const links = await env.DB.prepare("SELECT COUNT(*) AS n FROM magic_links WHERE email = 'sam@example.com'").first<{ n: number }>();
    expect(links?.n).toBe(0);
    expect((await env.CACHE.list({ prefix: "pt:" })).keys).toEqual([]);
    expect((await api("GET", "/api/session", { cookie })).status).toBe(200);
    expect(((await (await api("GET", "/api/session", { cookie })).json()) as any).authenticated).toBe(false);
    // The other account is untouched.
    expect((await api("GET", "/api/preferences", { cookie: keep.cookie })).status).toBe(200);
  });
});

describe("cross-origin rules", () => {
  const PAGES = "https://breezebot.example.pages.dev";
  const cross = () => testEnv({ ALLOWED_ORIGINS: `${PAGES}/, https://other.example.com, *` });

  it("refuses state-changing requests that are not JSON", async () => {
    const { cookie } = await signIn();
    for (const type of ["text/plain", "application/x-www-form-urlencoded", "multipart/form-data"]) {
      const res = await api("POST", "/auth/logout", { cookie, headers: { "Content-Type": type }, body: "{}" });
      expect(res.status).toBe(415);
    }
    // Still signed in: the request was turned away before it did anything.
    expect((await api("GET", "/api/status", { cookie })).status).toBe(200);
    const ok = await api("POST", "/auth/logout", { cookie, headers: { "Content-Type": "application/json; charset=utf-8" } });
    expect(ok.status).toBe(200);
  });

  it("refuses state-changing requests from origins it was not told about", async () => {
    const { cookie } = await signIn();
    for (const origin of ["https://evil.example.net", "null", "http://localhost:9999"]) {
      const res = await api("DELETE", "/api/account", { cookie, origin, env: cross() });
      expect(res.status).toBe(403);
      expect(await res.json()).toMatchObject({ error: "origin_not_allowed" });
      expect(res.headers.get("Access-Control-Allow-Origin")).toBeNull();
    }
    expect((await api("GET", "/api/status", { cookie })).status).toBe(200);
    // The Worker's own origin is always fine.
    expect((await api("POST", "/api/indoor-temp", { cookie, origin: LOCAL, body: { temperature_f: 70 } })).status).toBe(200);
  });

  it("answers allowed origins with credentials and their own origin, never a wildcard", async () => {
    const { cookie } = await signIn();
    const res = await api("GET", "/api/session", { cookie, origin: PAGES, env: cross() });
    expect(res.headers.get("Access-Control-Allow-Origin")).toBe(PAGES);
    expect(res.headers.get("Access-Control-Allow-Credentials")).toBe("true");
    expect(res.headers.get("Vary")).toBe("Origin");

    const stranger = await api("GET", "/api/session", { cookie, origin: "https://evil.example.net", env: cross() });
    expect(stranger.headers.get("Access-Control-Allow-Origin")).toBeNull();
    // A "*" in the setting is dropped rather than honoured.
    const star = await api("GET", "/api/session", { origin: "*", env: cross() });
    expect(star.headers.get("Access-Control-Allow-Origin")).toBeNull();
  });

  it("answers preflight for allowed origins only", async () => {
    const ok = await api("OPTIONS", "/api/preferences", {
      origin: PAGES, env: cross(), headers: { "Access-Control-Request-Method": "PUT" },
    });
    expect(ok.status).toBe(204);
    expect(ok.headers.get("Access-Control-Allow-Origin")).toBe(PAGES);
    expect(ok.headers.get("Access-Control-Allow-Methods")).toContain("PUT");
    expect(ok.headers.get("Access-Control-Allow-Headers")).toBe("Content-Type");

    const no = await api("OPTIONS", "/api/preferences", { origin: "https://evil.example.net", env: cross() });
    expect(no.status).toBe(403);
    expect(no.headers.get("Access-Control-Allow-Origin")).toBeNull();
  });
});
