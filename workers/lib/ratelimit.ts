/**
 * A fixed-window rate limiter on D1.
 *
 * Good enough for what it guards (sign-in emails, address lookups, test
 * notifications): a caller can at worst get two windows' worth across a
 * window boundary. One statement per check, so concurrent requests can't
 * both slip under the limit.
 */
import { sha256Hex } from "./crypto";

export interface Limit {
  scope: string;
  limit: number;
  windowSeconds: number;
}

export const LIMITS = {
  magicLinkPerEmail: { scope: "magic-email", limit: 5, windowSeconds: 3600 },
  magicLinkPerIp: { scope: "magic-ip", limit: 20, windowSeconds: 3600 },
  signInPerIp: { scope: "signin-ip", limit: 60, windowSeconds: 3600 },
  lookupPerUser: { scope: "lookup", limit: 30, windowSeconds: 3600 },
  testNotificationPerUser: { scope: "test-notify", limit: 10, windowSeconds: 3600 },
} as const satisfies Record<string, Limit>;

/**
 * Count one use of `limit` by `subject` (an email, IP or user id).
 * Returns true if it is within the limit. The subject is hashed before it
 * is stored.
 */
export async function allow(db: D1Database, limit: Limit, subject: string, nowEpoch: number): Promise<boolean> {
  const key = `${limit.scope}:${await sha256Hex(subject)}`;
  const windowStart = Math.floor(nowEpoch / limit.windowSeconds) * limit.windowSeconds;
  const row = await db
    .prepare(
      `INSERT INTO rate_limits (key, window_start, count, expires_at) VALUES (?1, ?2, 1, ?3)
       ON CONFLICT (key) DO UPDATE SET
         count = CASE WHEN rate_limits.window_start = excluded.window_start
                      THEN rate_limits.count + 1 ELSE 1 END,
         window_start = excluded.window_start,
         expires_at = excluded.expires_at
       RETURNING count`,
    )
    .bind(key, windowStart, windowStart + limit.windowSeconds)
    .first<{ count: number }>();
  return (row?.count ?? 1) <= limit.limit;
}
