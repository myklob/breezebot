/**
 * Bindings, variables and secrets shared by the API Worker and the cron
 * Worker. Everything optional here really is optional: a deployment with
 * no Google client id simply doesn't offer Google sign-in.
 *
 * docs/DEPLOY.md lists what each one is for and where to set it.
 */

export interface Env {
  // ---- bindings ----
  DB: D1Database;
  /** Weather and air-quality cache. */
  CACHE: KVNamespace;
  /** The built web app, when the API Worker also serves it. */
  ASSETS?: Fetcher;

  // ---- variables (wrangler.jsonc "vars") ----
  /** Where the web app is served; magic links point here. */
  APP_URL?: string;
  /** Comma-separated origins allowed to call the API from a browser. */
  ALLOWED_ORIGINS?: string;
  /** "Lax" (default), "Strict" or "None". */
  COOKIE_SAMESITE?: string;
  GOOGLE_CLIENT_ID?: string;
  APPLE_CLIENT_ID?: string;
  /** Sender for magic links and email notifications, e.g. "BreezeBot <hello@example.com>". */
  EMAIL_FROM?: string;
  /** "true" skips email and returns the link in the response. Local development only. */
  DEV_MAGIC_LINKS?: string;
  NWS_USER_AGENT?: string;
  /** base64url uncompressed P-256 point (65 bytes). */
  VAPID_PUBLIC_KEY?: string;
  /** "mailto:…" or an https URL the push service can contact. */
  VAPID_SUBJECT?: string;
  /** Users polled per cron run. */
  CRON_BATCH_SIZE?: string;
  /** Outbound requests one cron run may make before it stops early. */
  CRON_MAX_SUBREQUESTS?: string;

  // ---- secrets (wrangler secret put) ----
  RESEND_API_KEY?: string;
  /** base64url 32-byte P-256 private scalar. */
  VAPID_PRIVATE_KEY?: string;
  AIRNOW_API_KEY?: string;
  PURPLEAIR_API_KEY?: string;
}

/** Kept in step with `nightcool.__version__`; the app shows it. */
export const VERSION = "0.2.0";

export const DEFAULT_NWS_USER_AGENT = "BreezeBot (https://github.com/myklob/breezebot)";

/** What the Python manual source falls back to (`IndoorTempConfig.manual_default_f`). */
export const DEFAULT_INDOOR_F = 71.0;

// The free plan allows 50 outbound requests per invocation. A user costs
// one to three in a normal poll (forecast, plus gusts and air quality if
// they use those), more on the rare poll that also sends notifications.
// Ten users stays inside that. The free plan's 10 ms of CPU per run may be
// the tighter limit; see docs/DEPLOY.md before raising it.
export const DEFAULT_CRON_BATCH_SIZE = 10;
export const DEFAULT_CRON_MAX_SUBREQUESTS = 45;

export type AuthMethod = "google" | "apple" | "magic_link";

function clean(value: string | undefined): string | null {
  const text = (value ?? "").trim();
  return text === "" ? null : text;
}

export function isTrue(value: string | undefined): boolean {
  return (value ?? "").trim().toLowerCase() === "true";
}

export function positiveInt(value: string | undefined, fallback: number, max: number): number {
  const n = Number.parseInt((value ?? "").trim(), 10);
  if (!Number.isFinite(n) || n < 1) return fallback;
  return Math.min(n, max);
}

export function googleClientId(env: Env): string | null {
  return clean(env.GOOGLE_CLIENT_ID);
}

export function appleClientId(env: Env): string | null {
  return clean(env.APPLE_CLIENT_ID);
}

/** True if email can actually be sent: a key and a sender are both needed. */
export function emailConfigured(env: Env): boolean {
  return clean(env.RESEND_API_KEY) !== null && clean(env.EMAIL_FROM) !== null;
}

/**
 * The web push signing keys, or null if any part is missing. The subject
 * is required as well as the key pair: push services (Apple's in
 * particular) turn away messages that don't say who to contact.
 */
export function vapidKeys(env: Env): { publicKey: string; privateKey: string; subject: string } | null {
  const publicKey = clean(env.VAPID_PUBLIC_KEY);
  const privateKey = clean(env.VAPID_PRIVATE_KEY);
  const subject = clean(env.VAPID_SUBJECT);
  if (publicKey === null || privateKey === null || subject === null) return null;
  if (!/^(mailto:.+@.+|https:\/\/.+)/.test(subject)) return null;
  return { publicKey, privateKey, subject };
}

export function webPushConfigured(env: Env): boolean {
  return vapidKeys(env) !== null;
}

export function vapidPublicKey(env: Env): string | null {
  return vapidKeys(env)?.publicKey ?? null;
}

/** Hosts a browser reaches a local dev server on. */
export function isLoopbackHost(hostname: string): boolean {
  const host = hostname.toLowerCase().replace(/^\[|\]$/g, "");
  return host === "localhost" || host === "127.0.0.1" || host === "::1" || host.endsWith(".localhost");
}

/**
 * DEV_MAGIC_LINKS hands a working sign-in link to whoever asks for one, so
 * it is honoured only when the request arrived on a loopback address. Set
 * by mistake in production, it does nothing.
 */
export function devMagicLinks(env: Env, requestUrl: URL): boolean {
  return isTrue(env.DEV_MAGIC_LINKS) && isLoopbackHost(requestUrl.hostname);
}

/** The sign-in methods this deployment can really complete. */
export function authMethods(env: Env, requestUrl: URL): AuthMethod[] {
  const methods: AuthMethod[] = [];
  if (googleClientId(env)) methods.push("google");
  if (appleClientId(env)) methods.push("apple");
  if (emailConfigured(env) || devMagicLinks(env, requestUrl)) methods.push("magic_link");
  return methods;
}

/** Origins other than our own that may call the API with credentials. */
export function allowedOrigins(env: Env): string[] {
  return (env.ALLOWED_ORIGINS ?? "")
    .split(",")
    .map((origin) => origin.trim().replace(/\/+$/, ""))
    .filter((origin) => origin !== "" && origin !== "*");
}

/**
 * True for a request that came over plain http from somewhere other than
 * this computer. A custom domain can still answer http. Signing in there
 * can't work, because browsers won't keep the session cookie.
 */
export function isInsecure(url: URL): boolean {
  return url.protocol === "http:" && !isLoopbackHost(url.hostname);
}

/**
 * Where the web app lives: APP_URL, or this Worker if it serves the app
 * itself. Always https, except on a local dev server: links that sign
 * someone in are built from it.
 */
export function appUrl(env: Env, requestUrl: URL): string {
  const configured = clean(env.APP_URL);
  if (configured !== null) {
    try {
      const url = new URL(configured);
      if (url.protocol === "https:" || (url.protocol === "http:" && isLoopbackHost(url.hostname))) {
        return url.origin + url.pathname.replace(/\/+$/, "");
      }
    } catch {
      // Fall through to our own origin rather than email a broken link.
    }
  }
  return isInsecure(requestUrl) ? `https://${requestUrl.host}` : requestUrl.origin;
}
