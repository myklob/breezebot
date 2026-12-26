/**
 * D1 access: every SQL statement the Workers run lives in this file, and
 * every one of them is parameterised.
 *
 * D1 counts queries per invocation (1,000 on the free plan) and a `batch()`
 * counts as one, so related reads and writes are batched. A batch is also
 * a transaction, which is what keeps a new account's rows, or a settings
 * save and its `active` flag, from being half-written.
 */
import {
  defaultPreferences,
  parseStoredPreferences,
  type StoredEstimate,
  type StoredPreferences,
  type UserState,
} from "./preferences";
import type { PushTarget } from "./webpush";

export type Provider = "google" | "apple" | "magic_link";

export interface User {
  id: string;
  email: string;
  name: string | null;
}

export function normalizeEmail(email: string): string {
  return email.trim().toLowerCase();
}

// ---- users and identities ----------------------------------------------------------

export async function getUserByEmail(db: D1Database, email: string): Promise<User | null> {
  return db.prepare("SELECT id, email, name FROM users WHERE email = ?1").bind(email).first<User>();
}

export async function getUserByIdentity(
  db: D1Database,
  provider: Provider,
  subject: string,
): Promise<User | null> {
  return db
    .prepare(
      `SELECT u.id, u.email, u.name FROM identities i JOIN users u ON u.id = i.user_id
       WHERE i.provider = ?1 AND i.subject = ?2`,
    )
    .bind(provider, subject)
    .first<User>();
}

/** The ways this user can sign in, oldest first. */
export async function listMethods(db: D1Database, userId: string): Promise<Provider[]> {
  const rows = await db
    .prepare("SELECT provider FROM identities WHERE user_id = ?1 ORDER BY id")
    .bind(userId)
    .all<{ provider: Provider }>();
  return [...new Set(rows.results.map((row) => row.provider))];
}

/** Create an account with its first sign-in method and its default settings. */
export async function createUser(
  db: D1Database,
  account: { email: string; name: string | null; provider: Provider; subject: string },
  nowEpoch: number,
): Promise<User> {
  const id = crypto.randomUUID();
  await db.batch([
    db
      .prepare("INSERT INTO users (id, email, name, created_at) VALUES (?1, ?2, ?3, ?4)")
      .bind(id, account.email, account.name, nowEpoch),
    db
      .prepare("INSERT INTO identities (user_id, provider, subject, created_at) VALUES (?1, ?2, ?3, ?4)")
      .bind(id, account.provider, account.subject, nowEpoch),
    db
      .prepare("INSERT INTO preferences (user_id, document, updated_at) VALUES (?1, ?2, ?3)")
      .bind(id, JSON.stringify(defaultPreferences()), nowEpoch),
    db.prepare("INSERT INTO user_state (user_id) VALUES (?1)").bind(id),
  ]);
  return { id, email: account.email, name: account.name };
}

/** Attach a sign-in method. Returns false if that identity is already taken. */
export async function addIdentity(
  db: D1Database,
  userId: string,
  provider: Provider,
  subject: string,
  nowEpoch: number,
): Promise<boolean> {
  const result = await db
    .prepare(
      `INSERT INTO identities (user_id, provider, subject, created_at) VALUES (?1, ?2, ?3, ?4)
       ON CONFLICT (provider, subject) DO NOTHING`,
    )
    .bind(userId, provider, subject, nowEpoch)
    .run();
  return result.meta.changes > 0;
}

export async function setUserNameIfMissing(db: D1Database, userId: string, name: string): Promise<void> {
  await db.prepare("UPDATE users SET name = ?2 WHERE id = ?1 AND name IS NULL").bind(userId, name).run();
}

/** Delete the account. Every table that references it cascades; sign-in
 * links are keyed by address rather than account, so they go explicitly. */
export async function deleteUser(db: D1Database, user: User): Promise<void> {
  await db.batch([
    db.prepare("DELETE FROM magic_links WHERE email = ?1").bind(user.email),
    db.prepare("DELETE FROM users WHERE id = ?1").bind(user.id),
  ]);
}

// ---- sessions ---------------------------------------------------------------------------

export interface SessionRow extends User {
  expires_at: number;
}

export async function insertSession(
  db: D1Database,
  tokenHash: string,
  userId: string,
  nowEpoch: number,
  expiresAt: number,
): Promise<void> {
  await db
    .prepare("INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?1, ?2, ?3, ?4)")
    .bind(tokenHash, userId, nowEpoch, expiresAt)
    .run();
}

export async function getSession(db: D1Database, tokenHash: string, nowEpoch: number): Promise<SessionRow | null> {
  return db
    .prepare(
      `SELECT u.id, u.email, u.name, s.expires_at FROM sessions s JOIN users u ON u.id = s.user_id
       WHERE s.token_hash = ?1 AND s.expires_at > ?2`,
    )
    .bind(tokenHash, nowEpoch)
    .first<SessionRow>();
}

export async function extendSession(db: D1Database, tokenHash: string, expiresAt: number): Promise<void> {
  await db.prepare("UPDATE sessions SET expires_at = ?2 WHERE token_hash = ?1").bind(tokenHash, expiresAt).run();
}

export async function deleteSession(db: D1Database, tokenHash: string): Promise<void> {
  await db.prepare("DELETE FROM sessions WHERE token_hash = ?1").bind(tokenHash).run();
}

// ---- magic links and link requests ---------------------------------------------------

export async function insertMagicLink(
  db: D1Database,
  tokenHash: string,
  email: string,
  nowEpoch: number,
  expiresAt: number,
): Promise<void> {
  await db
    .prepare("INSERT INTO magic_links (token_hash, email, created_at, expires_at) VALUES (?1, ?2, ?3, ?4)")
    .bind(tokenHash, email, nowEpoch, expiresAt)
    .run();
}

/**
 * Use up a sign-in link. One UPDATE both checks and marks it, so two
 * requests racing with the same token can't both succeed.
 * Returns the address it was sent to, or null if it is unknown, expired or spent.
 */
export async function consumeMagicLink(db: D1Database, tokenHash: string, nowEpoch: number): Promise<string | null> {
  const row = await db
    .prepare(
      `UPDATE magic_links SET used_at = ?2
       WHERE token_hash = ?1 AND used_at IS NULL AND expires_at > ?2
       RETURNING email`,
    )
    .bind(tokenHash, nowEpoch)
    .first<{ email: string }>();
  return row?.email ?? null;
}

export interface LinkRequest {
  user_id: string;
  provider: "google" | "apple";
  subject: string;
}

export async function insertLinkRequest(
  db: D1Database,
  tokenHash: string,
  request: LinkRequest,
  nowEpoch: number,
  expiresAt: number,
): Promise<void> {
  await db
    .prepare(
      `INSERT INTO link_requests (token_hash, user_id, provider, subject, created_at, expires_at)
       VALUES (?1, ?2, ?3, ?4, ?5, ?6)`,
    )
    .bind(tokenHash, request.user_id, request.provider, request.subject, nowEpoch, expiresAt)
    .run();
}

/**
 * Use up a link request, but only for the account it was issued for: a
 * token presented by someone signed in to a different account is left
 * untouched (and reported as not found).
 */
export async function consumeLinkRequest(
  db: D1Database,
  tokenHash: string,
  userId: string,
  nowEpoch: number,
): Promise<LinkRequest | null> {
  return db
    .prepare(
      `UPDATE link_requests SET used_at = ?3
       WHERE token_hash = ?1 AND user_id = ?2 AND used_at IS NULL AND expires_at > ?3
       RETURNING user_id, provider, subject`,
    )
    .bind(tokenHash, userId, nowEpoch)
    .first<LinkRequest>();
}

// ---- preferences and state -----------------------------------------------------------

interface StateRow {
  active: number;
  onboarded: number;
  last_polled_at: number | null;
  last_action: string | null;
  last_action_at: string | null;
  open_windows: string | null;
  away_since: string | null;
  opens_at: string | null;
  last_close_cause: string | null;
  last_close_at: string | null;
  indoor_temp_f: number | null;
  indoor_temp_at: string | null;
  indoor_estimate_f: number | null;
  indoor_estimate_at: string | null;
  indoor_estimate_typed_f: number | null;
  indoor_estimate_typed_at: string | null;
  last_signature: string | null;
}

const STATE_COLUMNS =
  "active, onboarded, last_polled_at, last_action, last_action_at, open_windows, away_since, " +
  "opens_at, last_close_cause, last_close_at, indoor_temp_f, indoor_temp_at, indoor_estimate_f, " +
  "indoor_estimate_at, indoor_estimate_typed_f, indoor_estimate_typed_at, last_signature";

function parseIdList(text: string | null): string[] {
  try {
    const value: unknown = JSON.parse(text ?? "[]");
    return Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : [];
  } catch {
    return [];
  }
}

function estimateFromRow(row: StateRow | null): StoredEstimate | null {
  if (row === null) return null;
  const { indoor_estimate_f, indoor_estimate_at, indoor_estimate_typed_f } = row;
  if (indoor_estimate_f === null || indoor_estimate_at === null || indoor_estimate_typed_f === null) {
    return null;
  }
  return {
    temperature_f: indoor_estimate_f,
    at: indoor_estimate_at,
    typed_f: indoor_estimate_typed_f,
    typed_at: row.indoor_estimate_typed_at,
  };
}

function stateFromRow(row: StateRow | null): UserState {
  return {
    active: Boolean(row?.active),
    onboarded: Boolean(row?.onboarded),
    last_polled_at: row?.last_polled_at ?? null,
    last_action: row?.last_action === "open" || row?.last_action === "close" ? row.last_action : null,
    last_action_at: row?.last_action_at ?? null,
    open_windows: parseIdList(row?.open_windows ?? null),
    away_since: row?.away_since ?? null,
    opens_at: row?.opens_at ?? null,
    last_close_cause: row?.last_close_cause ?? null,
    last_close_at: row?.last_close_at ?? null,
    indoor_temp_f: row?.indoor_temp_f ?? null,
    indoor_temp_at: row?.indoor_temp_at ?? null,
    indoor_estimate: estimateFromRow(row),
    last_signature: row?.last_signature ?? null,
  };
}

export interface Account {
  prefs: StoredPreferences;
  /** Which save of the settings this is; hand it back to `savePreferences`. */
  version: number;
  state: UserState;
  pushSubscriptions: number;
}

/** Everything stored about a user's house, in one round trip. */
export async function loadAccount(db: D1Database, userId: string): Promise<Account> {
  const [prefs, state, subs] = await db.batch([
    db.prepare("SELECT document, version FROM preferences WHERE user_id = ?1").bind(userId),
    db.prepare(`SELECT ${STATE_COLUMNS} FROM user_state WHERE user_id = ?1`).bind(userId),
    db.prepare("SELECT COUNT(*) AS n FROM push_subscriptions WHERE user_id = ?1").bind(userId),
  ]);
  const stored = prefs?.results[0] as { document: string; version: number } | undefined;
  return {
    prefs: parseStoredPreferences(stored?.document),
    version: stored?.version ?? 0,
    state: stateFromRow((state?.results[0] as StateRow | undefined) ?? null),
    pushSubscriptions: (subs?.results[0] as { n: number } | undefined)?.n ?? 0,
  };
}

/** Whether setup is still to be done: true until a location is saved. */
export async function needsOnboarding(db: D1Database, userId: string): Promise<boolean> {
  const row = await db.prepare("SELECT active FROM user_state WHERE user_id = ?1").bind(userId).first<{ active: number }>();
  return !row?.active;
}

/**
 * Save the settings document, if nobody else has saved since `version`
 * was read. Returns false when someone has; the caller reloads, applies
 * its change again and retries. Without this, two edits made a moment
 * apart in the app could each save a document missing the other's change.
 *
 * `user_state.active` is set from whatever document is stored afterwards,
 * so it is right whether or not this save was the one that landed.
 * `onboarded` is written only when given.
 */
export async function savePreferences(
  db: D1Database,
  userId: string,
  prefs: StoredPreferences,
  version: number,
  onboarded: boolean | null,
  nowEpoch: number,
): Promise<boolean> {
  const [saved] = await db.batch([
    db
      .prepare(
        `UPDATE preferences SET document = ?2, updated_at = ?3, version = version + 1
         WHERE user_id = ?1 AND version = ?4`,
      )
      .bind(userId, JSON.stringify(prefs), nowEpoch, version),
    db
      .prepare(
        `UPDATE user_state SET
           active = COALESCE((SELECT json_extract(document, '$.location') IS NOT NULL
                              FROM preferences WHERE user_id = ?1), 0),
           onboarded = COALESCE(?2, onboarded)
         WHERE user_id = ?1`,
      )
      .bind(userId, onboarded === null ? null : onboarded ? 1 : 0),
  ]);
  return (saved?.meta.changes ?? 0) > 0;
}

export async function setOnboarded(db: D1Database, userId: string, onboarded: boolean): Promise<void> {
  await db.prepare("UPDATE user_state SET onboarded = ?2 WHERE user_id = ?1").bind(userId, onboarded ? 1 : 0).run();
}

export async function setIndoorTemp(db: D1Database, userId: string, temperatureF: number, at: string): Promise<void> {
  await db
    .prepare("UPDATE user_state SET indoor_temp_f = ?2, indoor_temp_at = ?3 WHERE user_id = ?1")
    .bind(userId, temperatureF, at)
    .run();
}

// ---- push subscriptions -------------------------------------------------------------

/** Browsers one account may have subscribed at once. Past this, the oldest goes. */
export const MAX_PUSH_SUBSCRIPTIONS = 10;

export async function listPushSubscriptions(db: D1Database, userId: string): Promise<PushTarget[]> {
  const rows = await db
    .prepare("SELECT endpoint, p256dh, auth FROM push_subscriptions WHERE user_id = ?1 ORDER BY id")
    .bind(userId)
    .all<PushTarget>();
  return rows.results;
}

/**
 * Register a browser. Returns whether it is new to this account and how
 * many the account now has. A browser that re-subscribes (fresh keys, or a
 * different person signed in) replaces the row it had.
 */
export async function addPushSubscription(
  db: D1Database,
  userId: string,
  target: PushTarget,
  nowEpoch: number,
): Promise<{ added: boolean; total: number }> {
  const [existing, , , count] = await db.batch([
    db
      .prepare("SELECT 1 AS present FROM push_subscriptions WHERE endpoint = ?1 AND user_id = ?2")
      .bind(target.endpoint, userId),
    db
      .prepare(
        `INSERT INTO push_subscriptions (user_id, endpoint, p256dh, auth, created_at)
         VALUES (?1, ?2, ?3, ?4, ?5)
         ON CONFLICT (endpoint) DO UPDATE SET
           user_id = excluded.user_id, p256dh = excluded.p256dh, auth = excluded.auth,
           created_at = excluded.created_at`,
      )
      .bind(userId, target.endpoint, target.p256dh, target.auth, nowEpoch),
    db
      .prepare(
        `DELETE FROM push_subscriptions WHERE user_id = ?1 AND id NOT IN (
           SELECT id FROM push_subscriptions WHERE user_id = ?1
           ORDER BY created_at DESC, id DESC LIMIT ?2)`,
      )
      .bind(userId, MAX_PUSH_SUBSCRIPTIONS),
    db.prepare("SELECT COUNT(*) AS n FROM push_subscriptions WHERE user_id = ?1").bind(userId),
  ]);
  return {
    added: (existing?.results.length ?? 0) === 0,
    total: (count?.results[0] as { n: number } | undefined)?.n ?? 0,
  };
}

/** Remove one of this user's subscriptions. Returns whether there was one. */
export async function removePushSubscription(db: D1Database, userId: string, endpoint: string): Promise<boolean> {
  const result = await db
    .prepare("DELETE FROM push_subscriptions WHERE user_id = ?1 AND endpoint = ?2")
    .bind(userId, endpoint)
    .run();
  return result.meta.changes > 0;
}

// ---- history -------------------------------------------------------------------------------

export interface DecisionRow {
  ts: string;
  ts_epoch: number;
  action: string;
  cause: string | null;
  title: string;
  reason: string;
  windows: string[];
  indoor_f: number | null;
  outdoor_f: number | null;
  notified: boolean;
  /** The hour an "open" named, when it was sent ahead of time. */
  open_at: string | null;
}

function insertDecisionStatement(db: D1Database, userId: string, row: DecisionRow): D1PreparedStatement {
  return db
    .prepare(
      `INSERT INTO decisions
         (user_id, ts, ts_epoch, action, cause, title, reason, windows, indoor_f, outdoor_f, notified,
          open_at)
       VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12)`,
    )
    .bind(
      userId, row.ts, row.ts_epoch, row.action, row.cause, row.title, row.reason,
      JSON.stringify(row.windows), row.indoor_f, row.outdoor_f, row.notified ? 1 : 0, row.open_at,
    );
}

/** The most history rows shown as a list. */
export const MAX_HISTORY_EVENTS = 500;

/**
 * History rows at or after `sinceEpoch`, newest first: `events` to show as
 * a list (the newest `MAX_HISTORY_EVENTS`), and `told`, every notification
 * of the period, to add up. Summing the list instead would quietly leave
 * out the older part of a busy year.
 */
export async function listDecisions(
  db: D1Database,
  userId: string,
  sinceEpoch: number,
): Promise<{ events: DecisionRow[]; told: DecisionRow[] }> {
  const columns =
    "ts, ts_epoch, action, cause, title, reason, windows, indoor_f, outdoor_f, notified, open_at";
  const [events, told] = await db.batch([
    db
      .prepare(
        `SELECT ${columns} FROM decisions
         WHERE user_id = ?1 AND ts_epoch >= ?2 ORDER BY id DESC LIMIT ?3`,
      )
      .bind(userId, sinceEpoch, MAX_HISTORY_EVENTS),
    db
      .prepare(
        `SELECT ${columns} FROM decisions
         WHERE user_id = ?1 AND ts_epoch >= ?2 AND notified = 1 ORDER BY id DESC`,
      )
      .bind(userId, sinceEpoch),
  ]);
  return { events: decisionRows(events), told: decisionRows(told) };
}

function decisionRows(result: D1Result | undefined): DecisionRow[] {
  type Stored = Omit<DecisionRow, "windows" | "notified"> & { windows: string | null; notified: number };
  return ((result?.results ?? []) as unknown as Stored[]).map((row) => ({
    ...row,
    title: row.title ?? "",
    reason: row.reason ?? "",
    windows: parseIdList(row.windows),
    notified: Boolean(row.notified),
  }));
}

// ---- the cron job ----------------------------------------------------------------------

export interface PollRow {
  user: User;
  prefs: StoredPreferences;
  state: UserState;
}

/** The active users who have waited longest for a poll (never-polled first). */
export async function listUsersToPoll(db: D1Database, limit: number): Promise<PollRow[]> {
  const rows = await db
    .prepare(
      `SELECT u.id, u.email, u.name, p.document, ${STATE_COLUMNS.split(", ").map((c) => `s.${c}`).join(", ")}
       FROM user_state s
       JOIN users u ON u.id = s.user_id
       JOIN preferences p ON p.user_id = s.user_id
       WHERE s.active = 1
       ORDER BY s.last_polled_at ASC NULLS FIRST, s.user_id
       LIMIT ?1`,
    )
    .bind(limit)
    .all<User & StateRow & { document: string }>();
  return rows.results.map((row) => ({
    user: { id: row.id, email: row.email, name: row.name },
    prefs: parseStoredPreferences(row.document),
    state: stateFromRow(row),
  }));
}

export interface PollOutcome {
  /** New window state, when it changed. */
  window?: Pick<
    UserState,
    | "last_action" | "last_action_at" | "open_windows" | "away_since"
    | "opens_at" | "last_close_cause" | "last_close_at"
  >;
  /** Where the indoor temperature has got to, once windows have been open. */
  estimate?: StoredEstimate;
  /** History row to append, with the signature that goes with it. */
  decision?: { row: DecisionRow; signature: string };
  /** Push endpoints the push service says are gone for good. */
  goneEndpoints?: string[];
}

/** Write everything one poll produced, and stamp the user as polled, in one query. */
export async function savePollOutcome(
  db: D1Database,
  userId: string,
  outcome: PollOutcome,
  nowEpoch: number,
): Promise<void> {
  const statements: D1PreparedStatement[] = [
    db.prepare("UPDATE user_state SET last_polled_at = ?2 WHERE user_id = ?1").bind(userId, nowEpoch),
  ];
  if (outcome.window) {
    const w = outcome.window;
    statements.push(
      db
        .prepare(
          `UPDATE user_state SET last_action = ?2, last_action_at = ?3, open_windows = ?4, away_since = ?5,
             opens_at = ?6, last_close_cause = ?7, last_close_at = ?8
           WHERE user_id = ?1`,
        )
        .bind(
          userId, w.last_action, w.last_action_at, JSON.stringify(w.open_windows), w.away_since,
          w.opens_at, w.last_close_cause, w.last_close_at,
        ),
    );
  }
  if (outcome.estimate) {
    const e = outcome.estimate;
    statements.push(
      db
        .prepare(
          `UPDATE user_state SET indoor_estimate_f = ?2, indoor_estimate_at = ?3,
             indoor_estimate_typed_f = ?4, indoor_estimate_typed_at = ?5
           WHERE user_id = ?1`,
        )
        .bind(userId, e.temperature_f, e.at, e.typed_f, e.typed_at),
    );
  }
  if (outcome.decision) {
    statements.push(
      insertDecisionStatement(db, userId, outcome.decision.row),
      db
        .prepare("UPDATE user_state SET last_signature = ?2 WHERE user_id = ?1")
        .bind(userId, outcome.decision.signature),
    );
  }
  for (const endpoint of outcome.goneEndpoints ?? []) {
    statements.push(
      db.prepare("DELETE FROM push_subscriptions WHERE user_id = ?1 AND endpoint = ?2").bind(userId, endpoint),
    );
  }
  await db.batch(statements);
}

/**
 * Stamp a user as polled and nothing else. Used when their poll failed:
 * without it an account that fails every time would sit at the front of
 * the queue for good and take a place in every batch.
 */
export async function markPolled(db: D1Database, userId: string, nowEpoch: number): Promise<void> {
  await db.prepare("UPDATE user_state SET last_polled_at = ?2 WHERE user_id = ?1").bind(userId, nowEpoch).run();
}

export async function removeGoneSubscriptions(db: D1Database, userId: string, endpoints: string[]): Promise<void> {
  if (endpoints.length === 0) return;
  await db.batch(
    endpoints.map((endpoint) =>
      db.prepare("DELETE FROM push_subscriptions WHERE user_id = ?1 AND endpoint = ?2").bind(userId, endpoint),
    ),
  );
}

/** How long history is kept: as far back as the API will show it, and a bit. */
export const HISTORY_RETENTION_DAYS = 400;

/** Drop rows that can no longer be used. Run from the cron job. */
export async function purgeExpired(db: D1Database, nowEpoch: number): Promise<void> {
  // Spent and expired links are kept a day past expiry, which is plenty
  // for a late retry to get a clear "expired" answer.
  const day = 86400;
  await db.batch([
    db.prepare("DELETE FROM sessions WHERE expires_at <= ?1").bind(nowEpoch),
    db.prepare("DELETE FROM magic_links WHERE expires_at <= ?1").bind(nowEpoch - day),
    db.prepare("DELETE FROM link_requests WHERE expires_at <= ?1").bind(nowEpoch - day),
    db.prepare("DELETE FROM rate_limits WHERE expires_at <= ?1").bind(nowEpoch),
    db.prepare("DELETE FROM decisions WHERE ts_epoch < ?1").bind(nowEpoch - HISTORY_RETENTION_DAYS * day),
  ]);
}
