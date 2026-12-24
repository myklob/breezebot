/**
 * Decision history: what BreezeBot recommended, and when. One row per
 * change in the recommendation (or per notification sent), as in
 * `src/nightcool/history.py`; the rows themselves live in D1 (see db.ts).
 */
import { fmt1 } from "../engine/format";
import { dayNumber, parseIso } from "../engine/time";
import type { DecisionRow } from "./db";
import type { JsonObject } from "./http";

/** What makes two consecutive decisions "the same" for the history. */
export function decisionSignature(action: string, cause: string | null, windows: readonly string[]): string {
  return JSON.stringify([action, cause, [...windows].sort()]);
}

export function eventJson(row: DecisionRow): JsonObject {
  return {
    ts: row.ts,
    action: row.action,
    cause: row.cause,
    title: row.title,
    reason: row.reason,
    windows: row.windows,
    indoor_f: row.indoor_f,
    outdoor_f: row.outdoor_f,
    notified: row.notified,
  };
}

function localDay(ts: string, fallbackEpoch: number): number {
  try {
    return dayNumber(parseIso(ts));
  } catch {
    return Math.floor(fallbackEpoch / 86400);
  }
}

/** Roll events (any order) up into the numbers the history screen shows. */
export function summarize(events: readonly DecisionRow[], days: number): JsonObject {
  const ordered = [...events].sort((a, b) => a.ts_epoch - b.ts_epoch);
  const opens = ordered.filter((e) => e.action === "open" && e.notified);
  const closes = ordered.filter((e) => e.action === "close" && e.notified);
  let openHours = 0;
  let openedAt: number | null = null;
  for (const event of ordered) {
    if (!event.notified) continue;
    if (event.action === "open" && openedAt === null) {
      openedAt = event.ts_epoch;
    } else if (event.action === "close" && openedAt !== null && event.windows.length === 0) {
      // A "session" longer than a day means a CLOSE went missing.
      openHours += Math.min(Math.max(event.ts_epoch - openedAt, 0), 86400) / 3600;
      openedAt = null;
    }
  }
  return {
    days,
    open_notifications: opens.length,
    close_notifications: closes.length,
    // Counted by the date on the house's own clock, which is how each
    // timestamp was written.
    nights_with_cooling: new Set(opens.map((e) => localDay(e.ts, e.ts_epoch))).size,
    open_hours: Number(fmt1(openHours)),
  };
}
