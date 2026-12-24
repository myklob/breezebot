/**
 * What the shared code needs from whichever Worker is calling it: the
 * bindings, and a way to make outbound requests that is counted.
 */
import type { Env } from "./env";
import { FetchBudget, outboundFetch, type OutboundFetch } from "./http";

export interface Ctx {
  env: Env;
  fetch: OutboundFetch;
  budget: FetchBudget;
}

export function makeCtx(env: Env, maxSubrequests: number = Number.POSITIVE_INFINITY): Ctx {
  const budget = new FetchBudget(maxSubrequests);
  return { env, fetch: outboundFetch(budget), budget };
}

/**
 * Cache writes are a convenience. KV has a daily write quota on the free
 * plan; running out of it must slow things down, not break them.
 */
export async function cachePut(ctx: Ctx, key: string, value: unknown, ttlSeconds: number): Promise<void> {
  try {
    // KV refuses expirations under a minute.
    await ctx.env.CACHE.put(key, JSON.stringify(value), { expirationTtl: Math.max(60, ttlSeconds) });
  } catch (error) {
    console.warn(`cache write failed: ${error instanceof Error ? error.name : "error"}`);
  }
}

export async function cacheGet<T>(ctx: Ctx, key: string): Promise<T | null> {
  try {
    return await ctx.env.CACHE.get<T>(key, "json");
  } catch {
    // An unreadable entry is the same as no entry.
    return null;
  }
}
