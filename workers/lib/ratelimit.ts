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
  // Five an hour to one address from one network, so a stranger asking for
  // links to someone's address can't use up the five that person gets. The
  // second limit is what a stranger with many networks can send them.
  magicLinkPerEmailAndNetwork: { scope: "magic-email-net", limit: 5, windowSeconds: 3600 },
  magicLinkPerEmail: { scope: "magic-email", limit: 15, windowSeconds: 3600 },
  magicLinkPerIp: { scope: "magic-ip", limit: 20, windowSeconds: 3600 },
  signInPerIp: { scope: "signin-ip", limit: 60, windowSeconds: 3600 },
  lookupPerUser: { scope: "lookup", limit: 30, windowSeconds: 3600 },
  testNotificationPerUser: { scope: "test-notify", limit: 10, windowSeconds: 3600 },
} as const satisfies Record<string, Limit>;

/**
 * The part of an address that identifies one internet connection. An IPv6
 * connection normally comes with a /64 or more, so counting full IPv6
 * addresses would let one caller use a new one for every request.
 * Anything that isn't IPv6 comes back unchanged.
 */
export function networkOf(ip: string): string {
  const address = (ip.split("%")[0] ?? "").toLowerCase();
  if (!address.includes(":")) return ip;
  const mapped = /^::ffff:(\d+\.\d+\.\d+\.\d+)$/.exec(address);
  if (mapped) return mapped[1] as string;
  const [head = "", tail] = address.split("::");
  const groups = head === "" ? [] : head.split(":");
  if (tail !== undefined) {
    const after = tail === "" ? [] : tail.split(":");
    while (groups.length + after.length < 8) groups.push("0");
    groups.push(...after);
  }
  const prefix = groups.slice(0, 4).map((group) => (Number.parseInt(group, 16) || 0).toString(16));
  return `${prefix.join(":")}::/64`;
}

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

/** Take back one use counted by `allow`, for an attempt that came to nothing through no fault of the caller. */
export async function giveBack(db: D1Database, limit: Limit, subject: string, nowEpoch: number): Promise<void> {
  const windowStart = Math.floor(nowEpoch / limit.windowSeconds) * limit.windowSeconds;
  await db
    .prepare("UPDATE rate_limits SET count = count - 1 WHERE key = ?1 AND window_start = ?2 AND count > 0")
    .bind(`${limit.scope}:${await sha256Hex(subject)}`, windowStart)
    .run();
}
