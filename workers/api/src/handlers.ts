/**
 * The endpoints in docs/API.md, one function each. The shapes follow
 * `src/nightcool/web/app.py`, so the same web app runs against either
 * backend; where the hosted service differs, the difference is noted here
 * and in docs/API.md.
 */
import { PRESETS } from "../../engine/presets";
import { isValidTimeZone, localTimeIn, toIso, type LocalTime } from "../../engine/time";
import {
  linkIdentity,
  parseEmail,
  sendMagicLink,
  signInWithIdentity,
  verifyApple,
  verifyGoogle,
  verifyMagicLink,
} from "../../lib/auth";
import {
  addPushSubscription,
  deleteUser,
  listDecisions,
  listMethods,
  loadAccount,
  needsOnboarding,
  removeGoneSubscriptions,
  removePushSubscription,
  savePreferences,
  setIndoorTemp,
  setOnboarded,
  type Account,
  type User,
} from "../../lib/db";
import { EmailError } from "../../lib/email";
import {
  appleClientId,
  authMethods,
  googleClientId,
  vapidPublicKey,
  VERSION,
  webPushConfigured,
} from "../../lib/env";
import { geocode, GeocodeError, MAX_ADDRESS_LENGTH, MIN_ADDRESS_LENGTH } from "../../lib/geocode";
import { eventJson, summarize } from "../../lib/history";
import { assertPublicHttpsUrl, HttpError, isObject, safeErrorText, unprocessable, type JsonObject } from "../../lib/http";
import { sendNotification } from "../../lib/notify";
import { applyPreferences, preferencesJson, type StoredPreferences } from "../../lib/preferences";
import { allow, giveBack, LIMITS, networkOf, type Limit } from "../../lib/ratelimit";
import { createSession, endSession, sessionCookie } from "../../lib/sessions";
import { statusJson } from "../../lib/status";
import { cachedTimezone, forgetPoint, lookupTimezone, WeatherError } from "../../lib/weather";
import { decodeSubscriptionKeys } from "../../lib/webpush";
import type { RequestContext, Route } from "./types";

const MAX_ENDPOINT_LENGTH = 2048;
// Two saves that overlap are replayed in turn; this many tries is far more
// than one person's taps can collide.
const SAVE_ATTEMPTS = 4;
const PREFERENCE_SECTIONS = [
  "location", "preset", "schedule", "comfort_floor", "prefs", "warnings", "gating", "windows", "notifications",
];

function requireUser(rc: RequestContext): User {
  if (rc.session === null) throw new HttpError(401, "Sign in to continue.", "unauthenticated");
  return rc.session.user;
}

async function limit(
  rc: RequestContext,
  rule: Limit,
  subject: string,
  detail = "Too many attempts. Wait a while and try again.",
): Promise<void> {
  if (!(await allow(rc.env.DB, rule, subject, rc.now))) throw new HttpError(429, detail, "rate_limited");
}

async function userJson(rc: RequestContext, user: User): Promise<JsonObject> {
  return { id: user.id, email: user.email, name: user.name, methods: await listMethods(rc.env.DB, user.id) };
}

// ---- session and sign-in ------------------------------------------------------------

async function getSession(rc: RequestContext): Promise<JsonObject> {
  const shared = {
    mode: "hosted",
    version: VERSION,
    // Only the methods this deployment can complete, so the app shows no
    // button that would fail.
    auth: {
      methods: authMethods(rc.env, rc.url),
      google_client_id: googleClientId(rc.env),
      apple_client_id: appleClientId(rc.env),
    },
  };
  if (rc.session === null) {
    return { ...shared, authenticated: false, user: null, needs_onboarding: false };
  }
  const user = rc.session.user;
  return {
    ...shared,
    authenticated: true,
    user: await userJson(rc, user),
    needs_onboarding: await needsOnboarding(rc.env.DB, user.id),
  };
}

/** Start a session for `user` and describe it, as every sign-in route does. */
async function signedIn(rc: RequestContext, user: User): Promise<JsonObject> {
  // Whoever was signed in on this browser before is signed out first, so
  // their session doesn't linger in the database with no cookie pointing at it.
  await endSession(rc.env.DB, rc.request);
  const token = await createSession(rc.env.DB, user.id, rc.now);
  rc.cookies.length = 0;
  rc.cookies.push(sessionCookie(rc.env, rc.url, token));
  return {
    ok: true,
    user: await userJson(rc, user),
    needs_onboarding: await needsOnboarding(rc.env.DB, user.id),
  };
}

async function postGoogle(rc: RequestContext): Promise<JsonObject> {
  await limit(rc, LIMITS.signInPerIp, networkOf(rc.ip));
  const body = await rc.body();
  const identity = await verifyGoogle(rc.env, body.credential);
  return signedIn(rc, await signInWithIdentity(rc.env.DB, identity, rc.now));
}

async function postApple(rc: RequestContext): Promise<JsonObject> {
  await limit(rc, LIMITS.signInPerIp, networkOf(rc.ip));
  const body = await rc.body();
  const identity = await verifyApple(rc.env, body.id_token, body.nonce, body.name);
  return signedIn(rc, await signInWithIdentity(rc.env.DB, identity, rc.now));
}

/**
 * Email a sign-in link. The answer is the same whether or not the address
 * has an account, so this can't be used to find out who has signed up.
 * The refusals below (a malformed address, too many requests, the mail
 * service failing) don't depend on that either.
 */
async function postMagicLinkSend(rc: RequestContext): Promise<JsonObject> {
  const body = await rc.body();
  const email = parseEmail(body.email);
  if (email === null) throw unprocessable("Enter a valid email address.");
  if (!authMethods(rc.env, rc.url).includes("magic_link")) {
    throw new HttpError(400, "Email sign-in is not set up on this server.", "method_unavailable");
  }
  const network = networkOf(rc.ip);
  await limit(rc, LIMITS.magicLinkPerIp, network);
  const perEmail: [Limit, string][] = [
    [LIMITS.magicLinkPerEmailAndNetwork, `${email} ${network}`],
    [LIMITS.magicLinkPerEmail, email],
  ];
  for (const [rule, subject] of perEmail) {
    await limit(
      rc,
      rule,
      subject,
      "Too many sign-in emails to that address. A link sent in the last 24 hours still works if you " +
        "haven't used it, so check your inbox, or try again in an hour.",
    );
  }
  try {
    const { devLink } = await sendMagicLink(rc.ctx, rc.url, email, rc.now);
    return devLink === null ? { ok: true } : { ok: true, dev_link: devLink };
  } catch (error) {
    if (!(error instanceof EmailError)) throw error;
    console.error(`sign-in email failed: ${error.message}`);
    // Nothing was sent, so it doesn't count against the address. It does
    // count against the caller, who could otherwise keep a struggling mail
    // service busy without limit.
    for (const [rule, subject] of perEmail) await giveBack(rc.env.DB, rule, subject, rc.now);
    throw new HttpError(502, "The sign-in email couldn't be sent. Try again in a moment.", "email_failed");
  }
}

async function postMagicLinkVerify(rc: RequestContext): Promise<JsonObject> {
  await limit(rc, LIMITS.signInPerIp, networkOf(rc.ip));
  const body = await rc.body();
  return signedIn(rc, await verifyMagicLink(rc.env.DB, body.token, rc.now));
}

async function postLink(rc: RequestContext): Promise<JsonObject> {
  const user = requireUser(rc);
  const body = await rc.body();
  await linkIdentity(rc.env.DB, user, body.link_token, rc.now);
  return { ok: true, user: await userJson(rc, user) };
}

async function postLogout(rc: RequestContext): Promise<JsonObject> {
  const { endpoint } = await rc.body();
  await endSession(rc.env.DB, rc.request);
  if (rc.session && typeof endpoint === "string") {
    // The browser is unsubscribing too. They are signed out whether or not
    // this works, so it mustn't say otherwise; left behind, the entry goes
    // when the push service next reports it dead.
    await removePushSubscription(rc.env.DB, rc.session.user.id, endpoint).catch((error) => {
      console.error(`sign-out left a push subscription behind: ${safeErrorText(error)}`);
    });
  }
  rc.cookies.length = 0;
  rc.cookies.push(sessionCookie(rc.env, rc.url, null));
  return { ok: true };
}

async function deleteAccount(rc: RequestContext): Promise<JsonObject> {
  const user = requireUser(rc);
  await rc.body(); // Nothing in it is used; reading it applies the size limit.
  const { location } = (await loadAccount(rc.env.DB, user.id)).prefs;
  await deleteUser(rc.env.DB, user);
  if (location !== null) await forgetPoint(rc.ctx, location.latitude, location.longitude);
  rc.cookies.length = 0;
  rc.cookies.push(sessionCookie(rc.env, rc.url, null));
  return { ok: true };
}

// ---- status and settings -------------------------------------------------------------

async function getStatus(rc: RequestContext): Promise<JsonObject> {
  const user = requireUser(rc);
  const account = await loadAccount(rc.env.DB, user.id);
  return statusJson(rc.ctx, account.prefs, account.state, rc.now);
}

async function describePreferences(rc: RequestContext, user: User, account: Account): Promise<JsonObject> {
  const doc = preferencesJson(rc.env, account.prefs, account.state, {
    email: user.email,
    pushSubscriptions: account.pushSubscriptions,
  });
  const stored = account.prefs.location;
  if (stored !== null && stored.timezone === null && isObject(doc.location)) {
    // The zone couldn't be looked up when the place was saved. If the
    // forecast has turned it up since, show that.
    doc.location.timezone = await cachedTimezone(rc.ctx, stored.latitude, stored.longitude);
  }
  return doc;
}

async function getPreferences(rc: RequestContext): Promise<JsonObject> {
  const user = requireUser(rc);
  return describePreferences(rc, user, await loadAccount(rc.env.DB, user.id));
}

async function putPreferences(rc: RequestContext): Promise<JsonObject> {
  const user = requireUser(rc);
  const body = await rc.body();
  const flag = body.onboarded;
  if (flag !== undefined && flag !== null && typeof flag !== "boolean") {
    throw unprocessable("onboarded: must be true or false");
  }
  const onboarded = typeof flag === "boolean" ? flag : null;
  const changesSettings = PREFERENCE_SECTIONS.some((key) => body[key] !== undefined && body[key] !== null);

  if (!changesSettings) {
    if (onboarded !== null) await setOnboarded(rc.env.DB, user.id, onboarded);
    return describePreferences(rc, user, await loadAccount(rc.env.DB, user.id));
  }
  // Saving a place can mean an address lookup and a weather-service
  // lookup, so it shares the lookup endpoint's allowance.
  if (body.location !== undefined && body.location !== null) {
    await limit(rc, LIMITS.lookupPerUser, user.id);
  }
  for (let attempt = 0; attempt < SAVE_ATTEMPTS; attempt++) {
    const account = await loadAccount(rc.env.DB, user.id);
    const prefs = await applyPreferences(rc.ctx, account.prefs, body);
    if (await savePreferences(rc.env.DB, user.id, prefs, account.version, onboarded, rc.now)) {
      return describePreferences(rc, user, {
        ...account,
        prefs,
        state: {
          ...account.state,
          active: prefs.location !== null,
          onboarded: onboarded ?? account.state.onboarded,
        },
      });
    }
  }
  throw new HttpError(409, "Your settings were being changed somewhere else at the same time. Try again.");
}

async function getPresets(): Promise<JsonObject> {
  return {
    presets: Object.values(PRESETS).map((preset) => ({
      key: preset.key,
      name: preset.name,
      tagline: preset.tagline,
      description: preset.description,
      target_f: preset.target_f,
      min_indoor_f: preset.min_indoor_f,
      min_tolerable_outdoor_f: preset.min_tolerable_outdoor_f,
      band_f: preset.band_f,
    })),
  };
}

/** Resolve an address and check the forecast covers it. Saves nothing. */
async function postLocationLookup(rc: RequestContext): Promise<JsonObject> {
  const user = requireUser(rc);
  const body = await rc.body();
  const address = typeof body.address === "string" ? body.address.trim() : "";
  if (address.length < MIN_ADDRESS_LENGTH) {
    throw unprocessable(`address: at least ${MIN_ADDRESS_LENGTH} characters`);
  }
  if (address.length > MAX_ADDRESS_LENGTH) {
    throw unprocessable(`address: at most ${MAX_ADDRESS_LENGTH} characters`);
  }
  await limit(rc, LIMITS.lookupPerUser, user.id);
  let found;
  try {
    found = await geocode(rc.ctx, address);
  } catch (error) {
    if (error instanceof GeocodeError) throw unprocessable(error.message);
    throw error;
  }
  let timezone: string | null = null;
  let forecastAvailable = true;
  let detail: string | null = null;
  try {
    timezone = await lookupTimezone(rc.ctx, found.latitude, found.longitude);
  } catch (error) {
    if (!(error instanceof WeatherError)) throw error;
    forecastAvailable = false;
    detail = error.message;
  }
  return {
    matched_address: found.matched_address,
    latitude: found.latitude,
    longitude: found.longitude,
    timezone,
    forecast_available: forecastAvailable,
    detail,
  };
}

/** Now, on the house's own clock. */
function houseTime(rc: RequestContext, prefs: StoredPreferences): LocalTime {
  const zone = prefs.location?.timezone;
  return localTimeIn(rc.now, zone && isValidTimeZone(zone) ? zone : "UTC");
}

async function postIndoorTemp(rc: RequestContext): Promise<JsonObject> {
  const user = requireUser(rc);
  const body = await rc.body();
  const value = body.temperature_f;
  if (typeof value !== "number" || !Number.isFinite(value) || value <= -50 || value >= 150) {
    throw unprocessable("temperature_f: must be a number between -50 and 150");
  }
  // Stamped on the house's own clock, like every other time the app shows.
  const { prefs } = await loadAccount(rc.env.DB, user.id);
  await setIndoorTemp(rc.env.DB, user.id, value, toIso(houseTime(rc, prefs)));
  return { ok: true, indoor_f: value };
}

async function getHistory(rc: RequestContext): Promise<JsonObject> {
  const user = requireUser(rc);
  let days = 30;
  const asked = rc.url.searchParams.get("days");
  if (asked !== null) {
    days = /^\d{1,3}$/.test(asked) ? Number(asked) : 0;
    if (days < 1 || days > 365) throw unprocessable("days: must be a whole number from 1 to 365");
  }
  const [{ prefs }, { events, told }] = await Promise.all([
    loadAccount(rc.env.DB, user.id),
    listDecisions(rc.env.DB, user.id, rc.now - days * 86400),
  ]);
  return {
    days,
    events: events.map(eventJson),
    summary: summarize(told, days, prefs.schedule, houseTime(rc, prefs)),
  };
}

/** The savings estimate needs the thermal data log only a self-hosted install keeps. */
async function getSavings(): Promise<JsonObject> {
  return { model: null, reason: "hosted" };
}

// ---- notifications ------------------------------------------------------------------

async function getPushPublicKey(rc: RequestContext): Promise<JsonObject> {
  const key = vapidPublicKey(rc.env);
  if (key === null) throw new HttpError(404, "web push not configured");
  return { public_key: key };
}

async function postPushSubscribe(rc: RequestContext): Promise<JsonObject> {
  const user = requireUser(rc);
  const body = await rc.body();
  if (!webPushConfigured(rc.env)) throw new HttpError(409, "Web push is not set up on this server.");
  const keys = isObject(body.keys) ? body.keys : {};
  try {
    // The Worker will POST to this address later, so it has to be a public
    // https service, and the keys have to be usable when that time comes.
    assertPublicHttpsUrl(body.endpoint, "endpoint", MAX_ENDPOINT_LENGTH);
    decodeSubscriptionKeys(keys.p256dh, keys.auth);
  } catch (error) {
    throw unprocessable((error as Error).message);
  }
  const result = await addPushSubscription(
    rc.env.DB,
    user.id,
    // Kept exactly as the browser sent it: unsubscribing sends the same string.
    { endpoint: body.endpoint as string, p256dh: keys.p256dh as string, auth: keys.auth as string },
    rc.now,
  );
  return { ok: true, added: result.added, total: result.total };
}

async function postPushUnsubscribe(rc: RequestContext): Promise<JsonObject> {
  const user = requireUser(rc);
  const body = await rc.body();
  const endpoint = body.endpoint;
  if (typeof endpoint !== "string" || endpoint === "" || endpoint.length > MAX_ENDPOINT_LENGTH) {
    throw unprocessable("endpoint: must be the subscription's endpoint URL");
  }
  return { ok: true, removed: await removePushSubscription(rc.env.DB, user.id, endpoint) };
}

async function postNotificationTest(rc: RequestContext): Promise<JsonObject> {
  const user = requireUser(rc);
  await rc.body();
  await limit(rc, LIMITS.testNotificationPerUser, user.id);
  const { prefs } = await loadAccount(rc.env.DB, user.id);
  if (prefs.notifications.services.length === 0) {
    // The self-hosted backend would write the test to its own log. There
    // is no log anyone can read here, so say what's missing instead.
    throw unprocessable("No notification channel is switched on yet. Turn one on, then send a test.");
  }
  const result = await sendNotification(
    rc.ctx,
    user,
    prefs.notifications,
    "BreezeBot test",
    "If you can read this, notifications are working.",
    rc.now,
  );
  await removeGoneSubscriptions(rc.env.DB, user.id, result.goneEndpoints);
  if (result.delivered.length === 0) {
    throw new HttpError(502, `Could not send: ${result.problems.join("; ")}`);
  }
  return {
    ok: true,
    services: result.delivered,
    ...(result.problems.length > 0 ? { problems: result.problems } : {}),
  };
}

async function getHealth(): Promise<JsonObject> {
  return { ok: true, version: VERSION };
}

export const ROUTES: Route[] = [
  { method: "GET", path: "/healthz", auth: "optional", handler: getHealth },

  { method: "GET", path: "/api/session", auth: "optional", handler: getSession },
  { method: "GET", path: "/api/status", auth: "required", handler: getStatus },
  { method: "GET", path: "/api/preferences", auth: "required", handler: getPreferences },
  { method: "PUT", path: "/api/preferences", auth: "required", handler: putPreferences },
  // The same for everyone, so no session is asked for.
  { method: "GET", path: "/api/presets", auth: "optional", handler: getPresets },
  { method: "POST", path: "/api/location/lookup", auth: "required", handler: postLocationLookup },
  { method: "POST", path: "/api/indoor-temp", auth: "required", handler: postIndoorTemp },
  { method: "GET", path: "/api/history", auth: "required", handler: getHistory },
  { method: "GET", path: "/api/savings", auth: "optional", handler: getSavings },
  { method: "GET", path: "/api/push/public-key", auth: "optional", handler: getPushPublicKey },
  { method: "POST", path: "/api/push/subscribe", auth: "required", handler: postPushSubscribe },
  { method: "POST", path: "/api/push/unsubscribe", auth: "required", handler: postPushUnsubscribe },
  { method: "POST", path: "/api/notifications/test", auth: "required", handler: postNotificationTest },
  { method: "DELETE", path: "/api/account", auth: "required", handler: deleteAccount },

  { method: "POST", path: "/auth/google", auth: "optional", handler: postGoogle },
  { method: "POST", path: "/auth/apple", auth: "optional", handler: postApple },
  { method: "POST", path: "/auth/magic-link/send", auth: "optional", handler: postMagicLinkSend },
  { method: "POST", path: "/auth/magic-link/verify", auth: "optional", handler: postMagicLinkVerify },
  { method: "POST", path: "/auth/link", auth: "required", handler: postLink },
  { method: "POST", path: "/auth/logout", auth: "optional", handler: postLogout },
];
