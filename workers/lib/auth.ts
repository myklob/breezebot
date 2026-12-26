/**
 * Signing in: Google and Apple ID tokens, emailed magic links, and linking
 * a second sign-in method to an existing account.
 *
 * The rule that shapes this file: an email address that merely matches is
 * never enough to get into an existing account through Google or Apple.
 * The first sign-in with a new method gets a 409 and a link token, and the
 * method is attached only after signing in the way the account already
 * knows. A magic link is different, because using one is itself proof of
 * owning the address.
 */
import { createRemoteJWKSet, errors as joseErrors, jwtVerify, type JWTPayload } from "jose";

import type { Ctx } from "./context";
import { looksLikeToken, randomToken, sha256Hex, timingSafeEqual } from "./crypto";
import {
  addIdentity,
  consumeLinkRequest,
  consumeMagicLink,
  createUser,
  getUserByEmail,
  getUserByIdentity,
  insertLinkRequest,
  insertMagicLink,
  listMethods,
  normalizeEmail,
  setUserNameIfMissing,
  type Provider,
  type User,
} from "./db";
import { escapeHtml, sendEmail } from "./email";
import { appleClientId, appUrl, devMagicLinks, googleClientId, type Env } from "./env";
import { HttpError } from "./http";

const GOOGLE_JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs";
const GOOGLE_ISSUERS = ["accounts.google.com", "https://accounts.google.com"];
const APPLE_JWKS_URL = "https://appleid.apple.com/auth/keys";
const APPLE_ISSUER = "https://appleid.apple.com";

export const MAGIC_LINK_LIFETIME_S = 24 * 60 * 60;
export const LINK_REQUEST_LIFETIME_S = 15 * 60;

// Real ID tokens are one to two kilobytes.
const MAX_ID_TOKEN_LENGTH = 8192;
const MAX_NAME_LENGTH = 100;
const MAX_EMAIL_LENGTH = 254;
// Seconds of clock difference to forgive between us and the issuer.
const CLOCK_TOLERANCE_S = 30;

type KeySet = ReturnType<typeof createRemoteJWKSet>;
let keySets: Partial<Record<"google" | "apple", KeySet>> = {};

/** The provider's signing keys. jose fetches them on first use and keeps
 * them for the life of the isolate, refetching when a token names a key it
 * hasn't seen. */
function keySet(provider: "google" | "apple"): KeySet {
  keySets[provider] ??= createRemoteJWKSet(
    new URL(provider === "google" ? GOOGLE_JWKS_URL : APPLE_JWKS_URL),
  );
  return keySets[provider] as KeySet;
}

/** Drop the cached signing keys. Tests use this to swap key pairs. */
export function forgetSigningKeys(): void {
  keySets = {};
}

/** What a provider vouches for once its token checks out. */
export interface VerifiedIdentity {
  provider: "google" | "apple";
  subject: string;
  email: string | null;
  name: string | null;
}

export function cleanName(value: unknown): string | null {
  if (typeof value !== "string") return null;
  // Control characters have no business in a name.
  const name = value.replace(/[\u0000-\u001f\u007f]/g, "").trim().slice(0, MAX_NAME_LENGTH);
  return name === "" ? null : name;
}

export function parseEmail(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const email = normalizeEmail(value);
  if (email.length > MAX_EMAIL_LENGTH || !/^[^\s@<>"]+@[^\s@<>"]+\.[^\s@<>"]+$/.test(email)) return null;
  return email;
}

async function verifyIdToken(
  provider: "google" | "apple",
  label: string,
  token: unknown,
  issuer: string | string[],
  audience: string | null,
): Promise<JWTPayload> {
  if (audience === null) {
    throw new HttpError(400, `${label} sign-in is not set up on this server.`, "method_unavailable");
  }
  const invalid = new HttpError(401, `That ${label} sign-in could not be verified. Please try again.`, "invalid_credential");
  if (typeof token !== "string" || token === "" || token.length > MAX_ID_TOKEN_LENGTH) throw invalid;
  try {
    const { payload } = await jwtVerify(token, keySet(provider), {
      issuer,
      audience,
      algorithms: ["RS256"],
      clockTolerance: CLOCK_TOLERANCE_S,
      requiredClaims: ["sub", "exp"],
    });
    return payload;
  } catch (error) {
    // A bad token is the caller's problem. Not being able to fetch the
    // provider's keys is ours, and worth a different answer.
    // jose reports an error page or an unreadable answer from the provider as
    // a plain JOSEError, which has the generic code.
    const tokenProblem =
      error instanceof joseErrors.JOSEError &&
      error.code !== joseErrors.JOSEError.code &&
      !(error instanceof joseErrors.JWKSTimeout) &&
      !(error instanceof joseErrors.JWKSInvalid);
    if (tokenProblem) throw invalid;
    console.error(`could not fetch ${provider} signing keys: ${error instanceof Error ? error.name : "error"}`);
    throw new HttpError(502, `Could not reach ${label} to check the sign-in. Try again in a moment.`, "provider_unavailable");
  }
}

function claimIsTrue(value: unknown): boolean {
  // Google sends a boolean; Apple has been known to send the string.
  return value === true || value === "true";
}

/** Check a Google ID token (the `credential` Google Identity Services hands the page). */
export async function verifyGoogle(env: Env, credential: unknown): Promise<VerifiedIdentity> {
  const claims = await verifyIdToken("google", "Google", credential, GOOGLE_ISSUERS, googleClientId(env));
  const email = parseEmail(claims.email);
  if (email === null || !claimIsTrue(claims.email_verified)) {
    throw new HttpError(
      403,
      "Google hasn't verified the email address on that account, so it can't be used to sign in.",
      "email_unverified",
    );
  }
  return { provider: "google", subject: claims.sub as string, email, name: cleanName(claims.name) };
}

/**
 * Check an Apple ID token. If the app sent the nonce it started the
 * sign-in with, the token must carry it back: raw, or as its SHA-256 (the
 * form native clients send to Apple).
 */
export async function verifyApple(
  env: Env,
  idToken: unknown,
  nonce: unknown,
  name: unknown,
): Promise<VerifiedIdentity> {
  const claims = await verifyIdToken("apple", "Apple", idToken, APPLE_ISSUER, appleClientId(env));
  if (nonce !== undefined && nonce !== null && nonce !== "") {
    const claimed = typeof claims.nonce === "string" ? claims.nonce : "";
    const matches =
      typeof nonce === "string" &&
      claimed !== "" &&
      ((await timingSafeEqual(claimed, nonce)) || (await timingSafeEqual(claimed, await sha256Hex(nonce))));
    if (!matches) {
      throw new HttpError(401, "That Apple sign-in could not be verified. Please try again.", "invalid_credential");
    }
  }
  // Apple only shares an address it has verified (or its own relay
  // address), but says so explicitly; hold it to that.
  const email = claimIsTrue(claims.email_verified) ? parseEmail(claims.email) : null;
  // Apple sends the person's name once, to the page, on the very first
  // sign-in; it is never in the token. The app passes it along.
  return { provider: "apple", subject: claims.sub as string, email, name: cleanName(name) };
}

const PROVIDER_LABELS: Record<Provider, string> = {
  google: "Google",
  apple: "Apple",
  magic_link: "an emailed link",
};

/**
 * Turn a verified Google or Apple identity into a user.
 *
 * Known identity: that account. New identity, new address: a new account.
 * New identity whose address already has an account: HttpError 409
 * `link_required`, carrying a token for `POST /auth/link`.
 */
export async function signInWithIdentity(
  db: D1Database,
  identity: VerifiedIdentity,
  nowEpoch: number,
): Promise<User> {
  const known = await getUserByIdentity(db, identity.provider, identity.subject);
  if (known !== null) {
    if (known.name === null && identity.name !== null) {
      await setUserNameIfMissing(db, known.id, identity.name);
      known.name = identity.name;
    }
    return known;
  }
  const label = PROVIDER_LABELS[identity.provider];
  if (identity.email === null) {
    throw new HttpError(
      400,
      `${label} didn't share a verified email address, and an account needs one.`,
      "email_required",
    );
  }
  const existing = await getUserByEmail(db, identity.email);
  if (existing !== null) {
    const token = randomToken();
    await insertLinkRequest(
      db,
      await sha256Hex(token),
      { user_id: existing.id, provider: identity.provider, subject: identity.subject },
      nowEpoch,
      nowEpoch + LINK_REQUEST_LIFETIME_S,
    );
    const methods = await listMethods(db, existing.id);
    throw new HttpError(
      409,
      `There is already a BreezeBot account for ${identity.email}. Sign in the way you did ` +
        `before (${methods.map((m) => PROVIDER_LABELS[m]).join(" or ")}), and ${label} will be added to it.`,
      "link_required",
      { email: identity.email, existing_methods: methods, link_token: token },
    );
  }
  try {
    return await createUser(
      db,
      { email: identity.email, name: identity.name, provider: identity.provider, subject: identity.subject },
      nowEpoch,
    );
  } catch (error) {
    // Two first sign-ins at once: the other request made the account.
    const raced = await getUserByIdentity(db, identity.provider, identity.subject);
    if (raced !== null) return raced;
    throw error;
  }
}

/** Attach the sign-in method a link token stands for to the signed-in user. */
export async function linkIdentity(db: D1Database, user: User, linkToken: unknown, nowEpoch: number): Promise<void> {
  const invalid = new HttpError(
    400,
    "That link request is invalid or has expired. Sign in with the new method again to get a fresh one.",
    "invalid_link_token",
  );
  if (!looksLikeToken(linkToken)) throw invalid;
  const request = await consumeLinkRequest(db, await sha256Hex(linkToken), user.id, nowEpoch);
  if (request === null) throw invalid;
  const attached = await addIdentity(db, user.id, request.provider, request.subject, nowEpoch);
  if (!attached) {
    const owner = await getUserByIdentity(db, request.provider, request.subject);
    if (owner?.id !== user.id) {
      throw new HttpError(409, "That sign-in is already attached to another account.", "identity_in_use");
    }
  }
}

/**
 * Create a magic link for `email` and deliver it.
 *
 * The link always points at the configured app (or this Worker), never at
 * anything taken from the request, so it can't be turned into a redirect
 * to somewhere else. Returns the link only in local development mode.
 */
export async function sendMagicLink(
  ctx: Ctx,
  requestUrl: URL,
  email: string,
  nowEpoch: number,
): Promise<{ devLink: string | null }> {
  const token = randomToken();
  await insertMagicLink(ctx.env.DB, await sha256Hex(token), email, nowEpoch, nowEpoch + MAGIC_LINK_LIFETIME_S);
  const link = `${appUrl(ctx.env, requestUrl)}/?magic_token=${token}`;
  if (devMagicLinks(ctx.env, requestUrl)) return { devLink: link };

  const text =
    `Open this link to sign in to BreezeBot:\n\n${link}\n\n` +
    "It works once and expires in 24 hours. If you didn't ask for it, you can ignore this email.\n";
  const html =
    `<p>Open this link to sign in to BreezeBot:</p>` +
    `<p><a href="${escapeHtml(link)}">Sign in to BreezeBot</a></p>` +
    `<p>It works once and expires in 24 hours. If you didn't ask for it, you can ignore this email.</p>`;
  await sendEmail(ctx, { to: email, subject: "Your BreezeBot sign-in link", text, html });
  return { devLink: null };
}

/**
 * Use a magic link. Signs into the account with that address if there is
 * one, and creates it otherwise.
 */
export async function verifyMagicLink(db: D1Database, token: unknown, nowEpoch: number): Promise<User> {
  const invalid = new HttpError(
    400,
    "That sign-in link is invalid, has expired, or was already used. Ask for a new one.",
    "invalid_token",
  );
  if (!looksLikeToken(token)) throw invalid;
  const email = await consumeMagicLink(db, await sha256Hex(token), nowEpoch);
  if (email === null) throw invalid;

  const existing = await getUserByEmail(db, email);
  if (existing !== null) {
    // Record that this account has used an emailed link; a no-op after the first time.
    await addIdentity(db, existing.id, "magic_link", email, nowEpoch);
    return existing;
  }
  try {
    return await createUser(db, { email, name: null, provider: "magic_link", subject: email }, nowEpoch);
  } catch (error) {
    const raced = await getUserByEmail(db, email);
    if (raced !== null) return raced;
    throw error;
  }
}
