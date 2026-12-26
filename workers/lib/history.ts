/**
 * Decision history: what BreezeBot recommended, and when. One row per
 * change in the recommendation (or per notification sent), as in
 * `src/nightcool/history.py`; the rows themselves live in D1 (see db.ts).
 */
import { firstLeaveBetween } from "../engine/engine";
import { fmt1 } from "../engine/format";
import type { DailySchedule } from "../engine/models";
import { dayNumber, parseIso, type LocalTime } from "../engine/time";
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

/** `ts` as it was written, or the row's own epoch if that can't be read. */
function stampOf(ts: string, fallbackEpoch: number): LocalTime {
  try {
    return parseIso(ts);
  } catch {
    return { epoch: fallbackEpoch, offset: 0 };
  }
}

/**
 * Hours the windows were open, if the user did as they were told.
 *
 * `notified` is oldest first. Not every opening has a close: someone who
 * leaves the house shuts the windows on the way out and isn't sent one.
 */
function openHours(notified: readonly DecisionRow[], schedule: DailySchedule, now: LocalTime): number {
  let seconds = 0;
  let openedAt: LocalTime | null = null;
  let openWindows = new Set<string>();

  const end = (from: LocalTime, at: LocalTime): void => {
    // A session longer than a day means a close went missing.
    seconds += Math.min(Math.max(at.epoch - from.epoch, 0), 86400);
    openedAt = null;
  };

  for (const event of notified) {
    const at = stampOf(event.ts, event.ts_epoch);
    if (openedAt !== null) {
      const leftAt = firstLeaveBetween(openedAt, at, schedule);
      if (leftAt !== null) end(openedAt, leftAt);
    }
    if (event.action === "open") {
      if (openedAt === null) {
        openedAt = event.open_at === null ? at : stampOf(event.open_at, event.ts_epoch);
        openWindows = new Set();
      }
      for (const id of event.windows) openWindows.add(id);
    } else if (event.action === "close" && openedAt !== null) {
      for (const id of event.windows) openWindows.delete(id);
      if (event.windows.length === 0 || openWindows.size === 0) end(openedAt, at);
    }
  }
  if (openedAt !== null) end(openedAt, firstLeaveBetween(openedAt, now, schedule) ?? now);
  return seconds / 3600;
}

/**
 * Roll notifications (any order) up into the numbers the history screen
 * shows. `schedule` says when they leave the house (today's schedule stands
 * in for past ones), and windows that are still open count up to `now`.
 */
export function summarize(
  told: readonly DecisionRow[],
  days: number,
  schedule: DailySchedule,
  now: LocalTime,
): JsonObject {
  const ordered = told.filter((e) => e.notified).sort((a, b) => a.ts_epoch - b.ts_epoch);
  const opens = ordered.filter((e) => e.action === "open");
  const closes = ordered.filter((e) => e.action === "close");
  return {
    days,
    open_notifications: opens.length,
    close_notifications: closes.length,
    // Counted by the date on the house's own clock, which is how each
    // timestamp was written.
    nights_with_cooling: new Set(opens.map((e) => dayNumber(stampOf(e.ts, e.ts_epoch)))).size,
    open_hours: Number(fmt1(openHours(ordered, schedule, now))),
  };
}
