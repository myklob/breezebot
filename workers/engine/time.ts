/**
 * Wall-clock time without a time zone database.
 *
 * The engine needs local dates and clock times (which weekday is it, is it
 * past 07:30, what's "tomorrow at the same time") but must stay pure, so it
 * can't ask the runtime what time zone it's in. A `LocalTime` therefore
 * carries its own UTC offset, exactly like a Python `datetime` with a fixed
 * offset. The caller decides which offset applies (see `localTimeIn`).
 *
 * One consequence: arithmetic here never crosses a daylight-saving change.
 * "Tomorrow at 07:30" is computed with today's offset, so on the two nights
 * a year the clocks change, a close-by time can be an hour off. The Python
 * daemon uses the real zone and doesn't have that wobble.
 */

export interface LocalTime {
  /** Seconds since the Unix epoch. */
  epoch: number;
  /** Minutes east of UTC that this timestamp is expressed in. */
  offset: number;
}

export const SECONDS_PER_DAY = 86400;

function mod(a: number, n: number): number {
  return ((a % n) + n) % n;
}

/** Seconds on the local wall clock since 1970-01-01T00:00 local. */
function localSeconds(t: LocalTime): number {
  return t.epoch + t.offset * 60;
}

/** Local calendar day as a count of days; comparable across offsets the way
 * Python's `dt.date()` is. */
export function dayNumber(t: LocalTime): number {
  return Math.floor(localSeconds(t) / SECONDS_PER_DAY);
}

/** Monday = 0 … Sunday = 6, matching Python's `datetime.weekday()`. */
export function weekday(t: LocalTime): number {
  // 1970-01-01 was a Thursday (weekday 3).
  return mod(dayNumber(t) + 3, 7);
}

/** Seconds since local midnight. */
export function secondsOfDay(t: LocalTime): number {
  return mod(localSeconds(t), SECONDS_PER_DAY);
}

/** Parse "HH:MM" or "HH:MM:SS" into seconds since midnight. */
export function parseClock(clock: string): number {
  const match = /^(\d{1,2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?$/.exec(clock);
  if (!match) throw new Error(`invalid clock time ${JSON.stringify(clock)}; expected HH:MM`);
  const hours = Number(match[1]);
  const minutes = Number(match[2]);
  const seconds = Number(match[3] ?? 0);
  if (hours > 23 || minutes > 59 || seconds > 59) {
    throw new Error(`invalid clock time ${JSON.stringify(clock)}; expected HH:MM`);
  }
  return hours * 3600 + minutes * 60 + seconds;
}

/** The same local date as `t`, at clock time `clock` — Python's
 * `t.replace(hour=…, minute=…, second=0, microsecond=0)`. */
export function atClock(t: LocalTime, clock: string): LocalTime {
  const midnight = dayNumber(t) * SECONDS_PER_DAY - t.offset * 60;
  // Like the Python it mirrors, this keeps hours and minutes only.
  const seconds = Math.floor(parseClock(clock) / 60) * 60;
  return { epoch: midnight + seconds, offset: t.offset };
}

export function addSeconds(t: LocalTime, seconds: number): LocalTime {
  return { epoch: t.epoch + seconds, offset: t.offset };
}

/** "HH:MM" on `t`'s own wall clock — Python's `f"{t:%H:%M}"`. */
export function clockText(t: LocalTime): string {
  const seconds = secondsOfDay(t);
  const hh = String(Math.floor(seconds / 3600)).padStart(2, "0");
  const mm = String(Math.floor((seconds % 3600) / 60)).padStart(2, "0");
  return `${hh}:${mm}`;
}

export function sameInstant(a: LocalTime | null, b: LocalTime | null): boolean {
  if (a === null || b === null) return a === b;
  return a.epoch === b.epoch;
}

// ---- conversions at the edges (not used by the engine itself) -------------------

/** Parse an ISO 8601 timestamp, keeping the offset it was written with. */
export function parseIso(iso: string): LocalTime {
  const ms = Date.parse(iso);
  if (Number.isNaN(ms)) throw new Error(`invalid timestamp ${JSON.stringify(iso)}`);
  const match = /([+-])(\d{2}):?(\d{2})$/.exec(iso);
  let offset = 0;
  if (match) {
    offset = (match[1] === "-" ? -1 : 1) * (Number(match[2]) * 60 + Number(match[3]));
  }
  return { epoch: Math.floor(ms / 1000), offset };
}

/** ISO 8601 with the timestamp's own offset, e.g. 2026-07-14T21:15:00-06:00. */
export function toIso(t: LocalTime): string {
  const shifted = new Date(localSeconds(t) * 1000).toISOString().slice(0, 19);
  const sign = t.offset < 0 ? "-" : "+";
  const abs = Math.abs(t.offset);
  const hh = String(Math.floor(abs / 60)).padStart(2, "0");
  const mm = String(abs % 60).padStart(2, "0");
  return `${shifted}${sign}${hh}:${mm}`;
}

// Building a formatter costs far more than using one, and a poll converts
// every forecast hour, so each zone's formatter is kept. The cap is only
// there so that odd spellings of zone names can't grow this without end.
const MAX_FORMATTERS = 100;
const formatters = new Map<string, Intl.DateTimeFormat>();

/** Throws RangeError if `timeZone` isn't a zone this runtime knows. */
function formatterFor(timeZone: string): Intl.DateTimeFormat {
  let formatter = formatters.get(timeZone);
  if (formatter === undefined) {
    formatter = new Intl.DateTimeFormat("en-US", {
      timeZone,
      hourCycle: "h23",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
    if (formatters.size >= MAX_FORMATTERS) formatters.clear();
    formatters.set(timeZone, formatter);
  }
  return formatter;
}

/** The UTC offset, in minutes, that `timeZone` has at `epoch`. */
export function offsetIn(epoch: number, timeZone: string): number {
  const parts = formatterFor(timeZone).formatToParts(new Date(epoch * 1000));
  const get = (type: string): number => Number(parts.find((p) => p.type === type)?.value);
  const asUtc = Date.UTC(
    get("year"), get("month") - 1, get("day"), get("hour"), get("minute"), get("second"),
  );
  return Math.round((asUtc / 1000 - Math.floor(epoch)) / 60);
}

/** `epoch` on the wall clock of an IANA time zone. */
export function localTimeIn(epoch: number, timeZone: string): LocalTime {
  return { epoch, offset: offsetIn(epoch, timeZone) };
}

export function isValidTimeZone(timeZone: string): boolean {
  try {
    formatterFor(timeZone);
    return true;
  } catch {
    return false;
  }
}
