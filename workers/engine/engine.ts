/**
 * Pure decision logic for opening/closing windows — a line-for-line port of
 * `src/nightcool/engine.py`. Read that file for the reasoning; this one
 * keeps the same names, the same order of checks and the same message text
 * so the two can be compared side by side.
 *
 * Both implementations run the corpus in `tests/fixtures/engine_corpus.json`
 * and must agree on every case (`engine.test.ts` here,
 * `tests/test_engine_corpus.py` there). If you change behaviour, change the
 * Python first, regenerate the corpus, then make this file pass again.
 *
 * No I/O, no clock, no globals: everything is passed in.
 */
import { fmt0, fmt1 } from "./format";
import {
  defaultComfortFloor,
  defaultGating,
  defaultPrefs,
  defaultSchedule,
  defaultWarnings,
  WEEKDAY_KEYS,
  type ComfortFloor,
  type DailySchedule,
  type DaySchedule,
  type Gating,
  type Prefs,
  type WarningPrefs,
  type Window,
} from "./models";
import {
  addSeconds,
  atClock,
  clockText,
  dayNumber,
  parseClock,
  sameInstant,
  secondsOfDay,
  SECONDS_PER_DAY,
  weekday,
  type LocalTime,
} from "./time";

// Don't pester the user about an opportunity more than this far in advance.
export const OPEN_LOOKAHEAD_HOURS = 2;
// An opening this close counts as "now"; further off, the notification says when.
export const OPEN_SOON_MINUTES = 10;
// Opening to air that's far above the day's target is wasted effort.
export const USEFUL_DELTA_OVER_TARGET_F = 5.0;
// Default first-order thermal rate (1/hour) with the windows open.
export const DEFAULT_OPEN_ALPHA_PER_HR = 0.6;
// The same rate with the house closed up: slow drift toward outdoor.
export const DEFAULT_CLOSED_ALPHA_PER_HR = 0.05;
// Covered windows (eave, awning) shrug off light rain.
export const COVERED_RAIN_LIMIT_PCT = 60.0;
// After the user leaves for the day, don't suggest re-opening for this long
// (or until the cooling window they left during ends, whichever is first).
export const AWAY_HOLD_HOURS = 8;
// How far back to look for a leave time since the last OPEN.
export const MAX_LEAVE_SCAN_DAYS = 8;
// Until it has moved this far, the indoor estimate is just the typed reading.
export const ESTIMATE_MOVED_F = 0.5;
// A shut house warms back up between these hours, and holds overnight.
export const DRIFT_START_HOUR = 9;
export const DRIFT_END_HOUR = 21;
export const MAX_ESTIMATE_GAP_HOURS = 24;
// From this hour on, the target is the one for the morning being cooled
// toward; and someone who left in the morning is taken to be home again.
export const EVENING_START_HOUR = 17;
// A routine close this soon before `leave_at` is left for the way out.
export const CLOSE_ON_THE_WAY_OUT_MINUTES = 90;
// Opening up for less time than this isn't worth the walk round the house.
export const MIN_USEFUL_OPEN_MINUTES = 45;
// After a CLOSE caused by the air or the weather, opening again needs the
// same reading to be this far inside the limit...
export const REOPEN_AQI_FRACTION = 0.10;
export const REOPEN_DEW_POINT_F = 2.0;
export const REOPEN_RAIN_PCT = 5.0;
export const REOPEN_GUST_MPH = 2.0;
export const REOPEN_WIND_DEG = 25.0;
// ...but only while that close is recent. Later on the limit is just the limit.
export const REOPEN_MARGIN_HOURS = 6;

export type Action = "open" | "close" | "wait_until" | "summary";

// Closes with these causes are "routine": if you're about to leave the house
// anyway, you'll shut the windows on the way out.
export const ROUTINE_CLOSE_CAUSES: readonly (string | null)[] = [null, "warmup"];

/** One hour of weather, normalized across providers. */
export interface HourlyForecast {
  timestamp: LocalTime;
  temperature_f: number;
  wind_speed_mph: number;
  wind_gust_mph: number;
  /** Where the wind blows from. Null on a calm hour: no direction to block. */
  wind_direction_deg: number | null;
  rain_chance_pct: number;
  // null means "unknown"; an enabled gate lets unknown through.
  dew_point_f: number | null;
  aqi: number | null;
}

/** Engine output: what to tell the user, if anything. */
export interface Decision {
  action: Action;
  /** Windows to open (OPEN) or to close (CLOSE; empty means all of them). */
  eligible_windows: string[];
  open_at: LocalTime | null;
  close_at: LocalTime | null;
  reason: string;
  warnings: string[];
  /** Stable, machine-readable code for why. */
  cause: string | null;
  expected_indoor_f: number | null;
}

/** One hour of the projected plan, for charts. */
export interface TimelinePoint {
  timestamp: LocalTime;
  outdoor_f: number;
  indoor_f: number;
  windows_open: boolean;
}

/** What the user has been told so far — the engine's only memory. */
export interface WindowState {
  last_action: string | null;
  last_action_at: LocalTime | null;
  /** From the last OPEN, and not asked closed since. */
  open_windows: string[];
  /** Set when the user is assumed to have closed up and left for the day. */
  away_since: LocalTime | null;
  /** The hour the last OPEN named, if it was still ahead: until then the windows are shut. */
  opens_at: LocalTime | null;
  /** The last CLOSE sent, whole or partial. */
  last_close_cause: string | null;
  last_close_at: LocalTime | null;
}

export function emptyWindowState(): WindowState {
  return {
    last_action: null, last_action_at: null, open_windows: [], away_since: null,
    opens_at: null, last_close_cause: null, last_close_at: null,
  };
}

/** True if the user was told to open at a time that hasn't come yet. */
export function openingIsAhead(state: WindowState, now: LocalTime): boolean {
  return state.last_action === "open" && state.opens_at !== null && now.epoch < state.opens_at.epoch;
}

/** The windows that are open at `now`, if the user did as they were told. */
export function windowsOpenNow(state: WindowState, now: LocalTime): string[] {
  return openingIsAhead(state, now) ? [] : state.open_windows;
}

/** Why the user was last told to close, while that is recent enough to want
 * a margin before opening again (see `globalBlocker`). */
export function recentCloseCause(state: WindowState, now: LocalTime): string | null {
  if (state.last_close_at === null) return null;
  if (now.epoch - state.last_close_at.epoch >= REOPEN_MARGIN_HOURS * 3600) return null;
  return state.last_close_cause;
}

/** Where the indoor temperature has probably got to since it was typed in. */
export interface IndoorEstimate {
  temperature_f: number;
  at: LocalTime;
  /** Which reading this follows from. `typed_at` is only compared, never read as a time. */
  typed_f: number;
  typed_at: string | null;
}

/** Why no window should be open during some hour. */
interface Blocker {
  cause: string;
  now_text: string; // Full sentence(s), for a CLOSE happening now.
  later_text: string; // Clause, for "Close by HH:MM — <clause>."
}

function decision(
  action: Action,
  eligible_windows: string[],
  open_at: LocalTime | null,
  close_at: LocalTime | null,
  reason: string,
  extra: Partial<Pick<Decision, "warnings" | "cause" | "expected_indoor_f">> = {},
): Decision {
  return {
    action,
    eligible_windows,
    open_at,
    close_at,
    reason,
    warnings: extra.warnings ?? [],
    cause: extra.cause ?? null,
    expected_indoor_f: extra.expected_indoor_f ?? null,
  };
}

function forWeekday(schedule: DailySchedule, day: number): DaySchedule {
  return schedule[WEEKDAY_KEYS[day] as (typeof WEEKDAY_KEYS)[number]];
}

/** True if `directionDeg` is inside the user's bad-wind arc. */
function inBadSector(directionDeg: number | null, sector: [number, number] | null): boolean {
  if (sector === null || directionDeg === null) return false;
  const [lo, hi] = sector;
  if (lo <= hi) return lo <= directionDeg && directionDeg <= hi;
  return directionDeg >= lo || directionDeg <= hi;
}

/** `sector` with `marginDeg` added at both ends (the full circle at most). */
function widenSector(sector: [number, number] | null, marginDeg: number): [number, number] | null {
  if (sector === null || marginDeg === 0) return sector;
  const [lo, hi] = sector;
  const mod360 = (x: number): number => ((x % 360) + 360) % 360;
  if (mod360(hi - lo) + 2 * marginDeg >= 360) return [0, 360];
  return [mod360(lo - marginDeg), mod360(hi + marginDeg)];
}

/**
 * The reason, if any, that the whole house should be closed during `hour`.
 *
 * `windowsOpen` selects which edge of the hysteresis band applies: to start
 * cooling, outdoor must be `hysteresis_f` cooler than indoor; once the
 * windows are open they stay open until outdoor is no cooler than indoor.
 * `closedFor` is the cause of a recent CLOSE: that one reading then has to be
 * clearly inside its limit before the house is opened again.
 */
function globalBlocker(
  hour: HourlyForecast,
  indoorTempF: number,
  prefs: Prefs,
  warnings: WarningPrefs,
  gating: Gating,
  sectorGlobal: boolean,
  windowsOpen = false,
  closedFor: string | null = null,
  indoorIsEstimate = false,
): Blocker | null {
  if (gating.max_aqi !== null && hour.aqi !== null && hour.aqi > gating.max_aqi) {
    return {
      cause: "air_quality",
      now_text:
        `Air quality index is ${fmt0(hour.aqi)}, above your limit of ` +
        `${fmt0(gating.max_aqi)}. Keep that air outside.`,
      later_text: `air quality index rises to ${fmt0(hour.aqi)}`,
    };
  }
  if (
    closedFor === "air_quality" &&
    gating.max_aqi !== null &&
    hour.aqi !== null &&
    hour.aqi > gating.max_aqi * (1 - REOPEN_AQI_FRACTION)
  ) {
    const text =
      `Air quality index is ${fmt0(hour.aqi)}, only just under your limit of ${fmt0(gating.max_aqi)}.`;
    return {
      cause: "air_quality",
      now_text: `${text} Waiting for it to clear a little more.`,
      later_text: text,
    };
  }
  if (
    gating.max_dew_point_f !== null &&
    hour.dew_point_f !== null &&
    hour.dew_point_f > gating.max_dew_point_f
  ) {
    return {
      cause: "humidity",
      now_text:
        `Outdoor dew point is ${fmt0(hour.dew_point_f)}°F, above your ` +
        `${fmt0(gating.max_dew_point_f)}°F limit. Too muggy to let in.`,
      later_text: `dew point rises to ${fmt0(hour.dew_point_f)}°F`,
    };
  }
  if (
    closedFor === "humidity" &&
    gating.max_dew_point_f !== null &&
    hour.dew_point_f !== null &&
    hour.dew_point_f > gating.max_dew_point_f - REOPEN_DEW_POINT_F
  ) {
    const text =
      `Outdoor dew point is ${fmt0(hour.dew_point_f)}°F, only just under your ` +
      `${fmt0(gating.max_dew_point_f)}°F limit.`;
    return {
      cause: "humidity",
      now_text: `${text} Waiting for the air to dry a little more.`,
      later_text: text,
    };
  }
  const direction = hour.wind_direction_deg;
  if (
    sectorGlobal && direction !== null && inBadSector(direction, warnings.bad_wind_sector_deg)
  ) {
    return {
      cause: "wind",
      now_text: `Wind is from ${fmt0(direction)}°, inside your blocked sector.`,
      later_text: "wind swings into your blocked sector",
    };
  }
  if (
    sectorGlobal &&
    closedFor === "wind" &&
    direction !== null &&
    inBadSector(direction, widenSector(warnings.bad_wind_sector_deg, REOPEN_WIND_DEG))
  ) {
    const text =
      `Wind is from ${fmt0(direction)}°, only just outside your blocked sector.`;
    return {
      cause: "wind",
      now_text: `${text} Waiting for it to swing further round.`,
      later_text: text,
    };
  }
  if (hour.temperature_f < prefs.min_tolerable_outdoor_f) {
    return {
      cause: "too_cold",
      now_text:
        `Outdoor ${fmt1(hour.temperature_f)}°F is below your ` +
        `${fmt0(prefs.min_tolerable_outdoor_f)}°F minimum.`,
      later_text: `outdoor drops below ${fmt0(prefs.min_tolerable_outdoor_f)}°F`,
    };
  }
  const threshold = indoorTempF - (windowsOpen ? 0.0 : prefs.hysteresis_f);
  if (hour.temperature_f > threshold) {
    // A threshold worked out from an estimate has no business with a decimal.
    const shown = indoorIsEstimate ? `about ${fmt0(threshold)}` : fmt1(threshold);
    return {
      cause: "warmup",
      now_text:
        `Outdoor warmed to ${fmt1(hour.temperature_f)}°F ` +
        `(threshold ${shown}°F). Trap the cool air.`,
      later_text: "outdoor warmed back up",
    };
  }
  return null;
}

/** Why `window` specifically should be shut during `hour`: [cause, text]. */
function windowBlocker(
  window: Window,
  hour: HourlyForecast,
  warnings: WarningPrefs,
  sectorPerWindow: boolean,
  closedFor: string | null = null,
): [string, string] | null {
  const sectorMargin = closedFor === "wind" ? REOPEN_WIND_DEG : 0;
  if (
    sectorPerWindow &&
    window.on_bad_wind_sector &&
    inBadSector(hour.wind_direction_deg, widenSector(warnings.bad_wind_sector_deg, sectorMargin))
  ) {
    return ["wind", "wind from your blocked direction"];
  }
  if (warnings.warn_on_rain) {
    let rainLimit: number | null;
    if (window.exposure === "exposed") rainLimit = warnings.max_rain_chance_pct;
    else if (window.exposure === "covered") {
      rainLimit = Math.max(COVERED_RAIN_LIMIT_PCT, warnings.max_rain_chance_pct);
    } else rainLimit = null;
    if (rainLimit !== null && closedFor === "rain") rainLimit -= REOPEN_RAIN_PCT;
    if (rainLimit !== null && hour.rain_chance_pct > rainLimit) {
      return ["rain", `rain chance ${fmt0(hour.rain_chance_pct)}%`];
    }
  }
  const gustLimit = warnings.max_gust_mph - (closedFor === "gusts" ? REOPEN_GUST_MPH : 0);
  if (
    warnings.warn_on_gusts &&
    window.security === "unsecure" &&
    hour.wind_gust_mph > gustLimit
  ) {
    return ["gusts", `gusts to ${fmt0(hour.wind_gust_mph)} mph`];
  }
  return null;
}

/** True if `hour` is worth opening for, ignoring per-window concerns. */
function hourPassesOpenCriteria(
  hour: HourlyForecast,
  indoorTempF: number,
  prefs: Prefs,
  targetF: number,
  warnings: WarningPrefs,
  gating: Gating | null = null,
  sectorGlobal = true,
  windowsOpen = false,
  closedFor: string | null = null,
): boolean {
  if (hour.temperature_f > targetF + USEFUL_DELTA_OVER_TARGET_F) return false;
  return (
    globalBlocker(
      hour, indoorTempF, prefs, warnings, gating ?? defaultGating(), sectorGlobal, windowsOpen,
      closedFor,
    ) === null
  );
}

/**
 * True if a closed-up house is warm enough to be worth opening: warmer than
 * the day's target, and clear of the comfort floor by the usual margin.
 */
function roomToCool(
  indoorTempF: number,
  targetF: number,
  comfortFloor: ComfortFloor,
  prefs: Prefs,
): boolean {
  return indoorTempF > Math.max(targetF, comfortFloor.min_indoor_f + prefs.hysteresis_f);
}

/** The target in force at `when`: from the evening on, it is tomorrow's that counts. */
export function targetFor(when: LocalTime, schedule: DailySchedule): number {
  const day =
    secondsOfDay(when) < EVENING_START_HOUR * 3600 ? when : addSeconds(when, SECONDS_PER_DAY);
  return forWeekday(schedule, weekday(day)).target_f;
}

/** When they leave the house on `day`'s date, or null if they don't. */
function leaveTimeOn(day: LocalTime, schedule: DailySchedule): LocalTime | null {
  const row = forWeekday(schedule, weekday(day));
  if (row.leave_at === null || row.home_all_day) return null;
  return atClock(day, row.leave_at);
}

/**
 * The next `leave_at` strictly after `after`, on `after`'s own wall clock.
 * Days without a leave time fall back to `prefs.quiet_hours_end`.
 */
function nextLeaveOrWake(after: LocalTime, schedule: DailySchedule, prefs: Prefs): LocalTime {
  const today = forWeekday(schedule, weekday(after));
  const candidate = atClock(after, today.leave_at ?? prefs.quiet_hours_end);
  if (candidate.epoch > after.epoch) return candidate;
  const tomorrow = addSeconds(after, SECONDS_PER_DAY);
  const at = forWeekday(schedule, weekday(tomorrow)).leave_at ?? prefs.quiet_hours_end;
  return atClock(tomorrow, at);
}

/** First-order model of indoor temp with the windows open. */
export function predictIndoorPath(
  indoorTempF: number,
  forecast: readonly HourlyForecast[],
  alphaPerHr: number = DEFAULT_OPEN_ALPHA_PER_HR,
): [LocalTime, number][] {
  const path: [LocalTime, number][] = [];
  const first = forecast[0];
  if (first === undefined) return path;
  let curT = indoorTempF;
  let prevTs = first.timestamp;
  for (const hour of forecast) {
    const dtHr = Math.max(0.0, (hour.timestamp.epoch - prevTs.epoch) / 3600.0);
    // Closed-form integration step for dT/dt = -α(T - T_out).
    curT = hour.temperature_f + (curT - hour.temperature_f) * Math.exp(-alphaPerHr * dtHr);
    path.push([hour.timestamp, curT]);
    prevTs = hour.timestamp;
  }
  return path;
}

/** Predicted indoor temperature at `when`, windows open from `tail[0]`. */
function predictIndoorAt(
  indoorTempF: number,
  tail: readonly HourlyForecast[],
  when: LocalTime,
  alphaPerHr: number,
): number {
  const first = tail[0] as HourlyForecast;
  let curT = indoorTempF;
  let curTs = first.timestamp;
  let outdoorF = first.temperature_f;
  for (const [ts, predicted] of predictIndoorPath(indoorTempF, tail, alphaPerHr)) {
    if (ts.epoch > when.epoch) break;
    curT = predicted;
    curTs = ts;
  }
  for (const hour of tail) {
    if (hour.timestamp.epoch <= when.epoch) outdoorF = hour.temperature_f;
  }
  const remainingHr = Math.max(0.0, (when.epoch - curTs.epoch) / 3600.0);
  return outdoorF + (curT - outdoorF) * Math.exp(-alphaPerHr * remainingHr);
}

/** First hour that is worth opening for *and* has a usable window. */
function findOpen(
  outdoor: readonly HourlyForecast[],
  indoorTempF: number,
  prefs: Prefs,
  schedule: DailySchedule,
  warnings: WarningPrefs,
  gating: Gating,
  windows: readonly Window[],
  sectorGlobal: boolean,
  sectorPerWindow: boolean,
  openIds: ReadonlySet<string> = new Set(),
  closedFor: string | null = null,
): [number | null, Window[], boolean] {
  const windowsOpen = windows.some((w) => openIds.has(w.id));
  let windowsBlocked = false;
  for (let i = 0; i < outdoor.length; i++) {
    const hour = outdoor[i] as HourlyForecast;
    if (
      !hourPassesOpenCriteria(
        hour, indoorTempF, prefs, targetFor(hour.timestamp, schedule), warnings, gating,
        sectorGlobal, windowsOpen, windowsOpen ? null : closedFor,
      )
    ) {
      continue;
    }
    const usable = windows.filter(
      (w) =>
        windowBlocker(w, hour, warnings, sectorPerWindow, openIds.has(w.id) ? null : closedFor) ===
        null,
    );
    if (usable.length > 0) return [i, usable, windowsBlocked];
    windowsBlocked = true;
  }
  return [null, [], windowsBlocked];
}

/** True if `outdoor[idx]` is only slightly warmer than inside, and not for long. */
function isWobble(
  outdoor: readonly HourlyForecast[],
  idx: number,
  indoorTempF: number,
  prefs: Prefs,
): boolean {
  const hour = outdoor[idx] as HourlyForecast;
  if (hour.temperature_f > indoorTempF + prefs.hysteresis_f) return false;
  const until = hour.timestamp.epoch + OPEN_LOOKAHEAD_HOURS * 3600;
  return outdoor
    .slice(idx + 1)
    .some((later) => later.timestamp.epoch <= until && later.temperature_f <= indoorTempF);
}

/**
 * When to close after opening at `start`, during `outdoor[openIdx]`:
 * [time, cause, clause].
 */
function findClose(
  outdoor: readonly HourlyForecast[],
  openIdx: number,
  start: LocalTime,
  indoorTempF: number,
  prefs: Prefs,
  floor: ComfortFloor,
  schedule: DailySchedule,
  warnings: WarningPrefs,
  gating: Gating,
  sectorGlobal: boolean,
  alphaPerHr: number,
): [LocalTime, string, string] {
  const tail = outdoor.slice(openIdx);
  const path = predictIndoorPath(indoorTempF, tail, alphaPerHr);
  const morning = nextLeaveOrWake(start, schedule, prefs);
  const leaving = leaveTimeOn(morning, schedule) !== null;
  const candidates: [LocalTime, string, string][] = [];
  for (let i = 1; i < tail.length; i++) {
    const hour = tail[i] as HourlyForecast;
    const predictedF = (path[i] as [LocalTime, number])[1];
    const blocker = globalBlocker(hour, predictedF, prefs, warnings, gating, sectorGlobal, true);
    if (blocker === null) continue;
    if (blocker.cause === "warmup") {
      if (isWobble(tail, i, predictedF, prefs)) continue;
      // `advance` leaves a warm-up this near leaving to the way out, so that
      // is the time to give.
      const untilLeaving = morning.epoch - hour.timestamp.epoch;
      if (leaving && untilLeaving >= 0 && untilLeaving <= CLOSE_ON_THE_WAY_OUT_MINUTES * 60) {
        continue;
      }
    }
    candidates.push([hour.timestamp, blocker.cause, blocker.later_text]);
    break;
  }
  for (const [ts, predictedF] of path) {
    if (predictedF <= floor.min_indoor_f) {
      candidates.push([
        ts, "comfort_floor", `indoor would hit ${fmt0(floor.min_indoor_f)}°F floor`,
      ]);
      break;
    }
  }
  candidates.push([morning, "morning", "morning routine"]);
  // Earliest wins; on a tie the first one listed, like Python's min().
  let best = candidates[0] as [LocalTime, string, string];
  for (const candidate of candidates) {
    if (candidate[0].epoch < best[0].epoch) best = candidate;
  }
  return best;
}

/** A CLOSE for just the already-open windows that `hour` makes unsafe. */
function windowsToClose(
  openWindows: Iterable<string> | null | undefined,
  windows: readonly Window[],
  hour: HourlyForecast,
  now: LocalTime,
  warnings: WarningPrefs,
  sectorPerWindow: boolean,
): Decision | null {
  const openIds = new Set(openWindows ?? []);
  const hits: [Window, [string, string]][] = [];
  for (const w of windows) {
    if (!openIds.has(w.id)) continue;
    const blocker = windowBlocker(w, hour, warnings, sectorPerWindow);
    if (blocker !== null) hits.push([w, blocker]);
  }
  const firstHit = hits[0];
  if (firstHit === undefined) return null;
  const [cause, text] = firstHit[1];
  const names = hits.map(([w]) => w.name).join(", ");
  return decision(
    "close", hits.map(([w]) => w.id), null, now, `Close ${names}: ${text}.`, { cause },
  );
}

/** True if `now` falls between quiet_hours_start and quiet_hours_end. */
export function isQuietHours(now: LocalTime, prefs: Prefs): boolean {
  const t = secondsOfDay(now);
  const start = parseClock(prefs.quiet_hours_start);
  const end = parseClock(prefs.quiet_hours_end);
  if (start <= end) return start <= t && t < end;
  return t >= start || t < end;
}

export interface DecideOptions {
  windows?: readonly Window[];
  prefs?: Prefs | null;
  comfort_floor?: ComfortFloor | null;
  warnings?: WarningPrefs | null;
  /** The windows that are open now (see `windowsOpenNow`). */
  open_windows?: Iterable<string> | null;
  /** The cause of a recent CLOSE (see `recentCloseCause`). */
  closed_for?: string | null;
  /** `indoor` was worked out rather than read (see `trackIndoor`). */
  indoor_is_estimate?: boolean;
  alpha_per_hr?: number;
}

/**
 * Decide whether to open, close, or wait. Pure function.
 *
 * `now` should be on the house's local clock: its weekday picks today's
 * schedule. `outdoor` is the hourly forecast with the current hour first.
 */
export function decide(
  now: LocalTime,
  schedule: DailySchedule | null,
  indoor: number,
  outdoor: readonly HourlyForecast[],
  gating: Gating | null = null,
  options: DecideOptions = {},
): Decision {
  const sched = schedule ?? defaultSchedule();
  const gate = gating ?? defaultGating();
  const prefs = options.prefs ?? defaultPrefs();
  const comfortFloor = options.comfort_floor ?? defaultComfortFloor();
  const warnings = options.warnings ?? defaultWarnings();
  const windows = [...(options.windows ?? [])];
  const openWindows = options.open_windows ?? null;
  const alphaPerHr = options.alpha_per_hr ?? DEFAULT_OPEN_ALPHA_PER_HR;

  const closedFor = options.closed_for ?? null;
  const isEstimate = options.indoor_is_estimate ?? false;

  const targetF = targetFor(now, sched);
  const sectorPerWindow = windows.some((w) => w.on_bad_wind_sector);
  const sectorGlobal = warnings.bad_wind_sector_deg !== null && !sectorPerWindow;
  const openIds = new Set(openWindows ?? []);
  const windowsOpen = windows.some((w) => openIds.has(w.id));

  // The floor needs no forecast, so an outage mustn't leave the house
  // cooling past it. With nothing open there's nothing to say about it.
  const floorF = comfortFloor.min_indoor_f;
  if (indoor <= floorF && (outdoor.length > 0 || windowsOpen)) {
    const reason = isEstimate
      ? `Going by the last temperature you entered, it's probably about ${fmt0(indoor)}°F inside ` +
        `now, at your ${fmt0(floorF)}°F comfort floor. Close up to keep the warmth in.`
      : `Indoor ${fmt1(indoor)}°F is at your ${fmt0(floorF)}°F ` +
        "comfort floor. Close up to keep the warmth in.";
    return decision("close", [], null, now, reason, { cause: "comfort_floor" });
  }

  const current = outdoor[0];
  if (current === undefined) {
    return decision("wait_until", [], null, null, "No forecast available.", {
      cause: "no_forecast",
    });
  }

  const blockerNow = globalBlocker(
    current, indoor, prefs, warnings, gate, sectorGlobal, windowsOpen,
    windowsOpen ? null : closedFor, isEstimate,
  );
  if (blockerNow !== null && blockerNow.cause === "air_quality") {
    return decision("close", [], null, now, blockerNow.now_text, { cause: blockerNow.cause });
  }

  if (!windowsOpen && !roomToCool(indoor, targetF, comfortFloor, prefs)) {
    let reason: string;
    if (indoor <= targetF) {
      const inside = isEstimate
        ? `It's probably about ${fmt0(indoor)}°F inside,`
        : `Indoor ${fmt1(indoor)}°F is`;
      reason = `${inside} already at or below your ${fmt0(targetF)}°F target.`;
    } else if (isEstimate) {
      reason =
        `It's probably about ${fmt0(indoor)}°F inside, close to your ` +
        `${fmt0(floorF)}°F comfort floor.`;
    } else {
      reason =
        `Indoor ${fmt1(indoor)}°F is only ${fmt1(indoor - floorF)}°F above your ` +
        `${fmt0(floorF)}°F comfort floor.`;
    }
    return decision("wait_until", [], null, null, reason, { cause: "at_target" });
  }

  const [openIdx, usable, windowsBlocked] = findOpen(
    outdoor, indoor, prefs, sched, warnings, gate,
    windows, sectorGlobal, sectorPerWindow, openIds, closedFor,
  );
  const lookahead = OPEN_LOOKAHEAD_HOURS * 3600;

  // What's wrong now comes before what may be fine later: someone whose
  // windows are open has to hear about it.
  if (
    windowsOpen &&
    blockerNow !== null &&
    !(blockerNow.cause === "warmup" && isWobble(outdoor, 0, indoor, prefs))
  ) {
    return decision("close", [], null, now, blockerNow.now_text, { cause: blockerNow.cause });
  }
  const partialClose = windowsToClose(openWindows, windows, current, now, warnings, sectorPerWindow);
  if (partialClose !== null) return partialClose;

  if (openIdx !== null && (outdoor[openIdx] as HourlyForecast).timestamp.epoch - now.epoch <= lookahead) {
    const openHour = outdoor[openIdx] as HourlyForecast;
    const start = openHour.timestamp.epoch > now.epoch ? openHour.timestamp : now;
    const [closeAt, closeCause, closeText] = findClose(
      outdoor, openIdx, start, indoor, prefs, comfortFloor, sched,
      warnings, gate, sectorGlobal, alphaPerHr,
    );
    // Windows that are shut stay shut unless there's time to do some good.
    // Ones that are open already may as well stay open to the end.
    if (windowsOpen || closeAt.epoch - start.epoch >= MIN_USEFUL_OPEN_MINUTES * 60) {
      // A routine close ("it warms up", "you leave") needs no comment;
      // anything else is worth saying why.
      const notes: string[] = [];
      let closeBy = "";
      if (closeCause !== "warmup" && closeCause !== "morning") {
        notes.push(`Close by ${clockText(closeAt)} — ${closeText}.`);
      } else if (closeAt.epoch - start.epoch < 20 * 3600) {
        // Further off than that, the time alone would read as today's.
        closeBy = ` Close by ${clockText(closeAt)}.`;
      }
      for (const w of usable) {
        for (const later of outdoor.slice(openIdx + 1)) {
          if (later.timestamp.epoch >= closeAt.epoch) break;
          const blocker = windowBlocker(w, later, warnings, sectorPerWindow);
          if (blocker !== null) {
            notes.push(`Close ${w.name} by ${clockText(later.timestamp)} — ${blocker[1]}.`);
            break;
          }
        }
      }
      const inside = isEstimate ? `about ${fmt0(indoor)}` : fmt1(indoor);
      const openTargetF = targetFor(openHour.timestamp, sched);
      return decision(
        "open",
        usable.map((w) => w.id),
        openHour.timestamp,
        closeAt,
        `Outdoor ${fmt1(openHour.temperature_f)}°F at ` +
          `${clockText(openHour.timestamp)}, indoor ${inside}°F ` +
          `(target ${fmt0(openTargetF)}°F).${closeBy}`,
        {
          warnings: notes,
          cause: "cooling",
          expected_indoor_f: predictIndoorAt(indoor, outdoor.slice(openIdx), closeAt, alphaPerHr),
        },
      );
    }
  }

  if (blockerNow !== null) {
    return decision("close", [], null, now, blockerNow.now_text, { cause: blockerNow.cause });
  }

  if (openIdx !== null && (outdoor[openIdx] as HourlyForecast).timestamp.epoch - now.epoch > lookahead) {
    const laterHour = outdoor[openIdx] as HourlyForecast;
    return decision(
      "wait_until",
      usable.map((w) => w.id),
      laterHour.timestamp,
      null,
      `Next cooling window opens around ${clockText(laterHour.timestamp)} ` +
        `(outdoor ${fmt1(laterHour.temperature_f)}°F).`,
      { cause: "not_yet" },
    );
  }
  if (windows.length === 0) {
    return decision(
      "wait_until", [], null, null,
      "No windows are configured, so there is nothing to open.",
      { cause: "no_windows" },
    );
  }
  if (windowsBlocked) {
    return decision(
      "wait_until", [], null, null,
      "It's cool enough outside, but rain or wind rules out every window.",
      { cause: "windows_blocked" },
    );
  }
  if (current.temperature_f > targetF + USEFUL_DELTA_OVER_TARGET_F) {
    return decision(
      "wait_until", [], null, null,
      `Outdoor ${fmt1(current.temperature_f)}°F is cooler than inside but ` +
        `still well above your ${fmt0(targetF)}°F target.`,
      { cause: "not_useful" },
    );
  }
  return decision("wait_until", [], null, null, "No worthwhile cooling window right now.", {
    cause: "no_opportunity",
  });
}

/** True if they leave the house so soon that a routine close can wait for the way out. */
function aboutToLeave(now: LocalTime, schedule: DailySchedule): boolean {
  const leaveAt = leaveTimeOn(now, schedule);
  if (leaveAt === null) return false;
  return (
    now.epoch < leaveAt.epoch && leaveAt.epoch <= now.epoch + CLOSE_ON_THE_WAY_OUT_MINUTES * 60
  );
}

/** When someone who left at `leftAt` can use an "open" again: by the
 * evening, and after `AWAY_HOLD_HOURS` at the latest. */
function homeAgainAt(leftAt: LocalTime): LocalTime {
  const evening = atClock(leftAt, `${EVENING_START_HOUR}:00`);
  const latest = addSeconds(leftAt, AWAY_HOLD_HOURS * 3600);
  return leftAt.epoch < evening.epoch && evening.epoch < latest.epoch ? evening : latest;
}

/** True between a day's `leave_at` and when they're taken to be home. */
function outForTheDay(when: LocalTime, schedule: DailySchedule): boolean {
  const leaveAt = leaveTimeOn(when, schedule);
  return (
    leaveAt !== null && leaveAt.epoch <= when.epoch && when.epoch < homeAgainAt(leaveAt).epoch
  );
}

/** Apply dedup + quiet-hours + daily-schedule rules to a decision. */
export function shouldNotify(
  rec: Decision,
  lastAction: string | null,
  now: LocalTime,
  options: { schedule?: DailySchedule | null; prefs?: Prefs | null } = {},
): boolean {
  const schedule = options.schedule ?? defaultSchedule();
  const prefs = options.prefs ?? defaultPrefs();

  if (rec.action === "open") {
    return lastAction !== "open" && !isQuietHours(now, prefs);
  }
  if (rec.action === "close") {
    if (lastAction !== "open") return false;
    if (ROUTINE_CLOSE_CAUSES.includes(rec.cause) && aboutToLeave(now, schedule)) return false;
    return true;
  }
  return false;
}

/**
 * Carry the estimate of the indoor temperature forward to `now`.
 * The rules are spelled out on the Python `track_indoor()`.
 */
export function trackIndoor(
  previous: IndoorEstimate | null,
  typedF: number,
  typedAt: string | null,
  state: WindowState,
  now: LocalTime,
  outdoorF: number | null,
): IndoorEstimate {
  const fresh: IndoorEstimate = { temperature_f: typedF, at: now, typed_f: typedF, typed_at: typedAt };
  if (previous === null || previous.typed_f !== typedF || previous.typed_at !== typedAt) return fresh;
  const elapsed = (now.epoch - previous.at.epoch) / 3600.0;
  if (elapsed > MAX_ESTIMATE_GAP_HOURS) return fresh;
  if (outdoorF === null || elapsed <= 0) return previous;

  let openFor = 0.0;
  if (state.last_action === "open" && state.open_windows.length > 0) {
    openFor = elapsed;
    if (state.opens_at !== null) {
      // Told ahead of time: shut until the hour that was named.
      const since = (now.epoch - state.opens_at.epoch) / 3600.0;
      openFor = Math.min(elapsed, Math.max(0.0, since));
    }
  }

  // Usually one 15-minute step; an hour at a time if polls were missed.
  let estimateF = previous.temperature_f;
  const clock = Math.floor(secondsOfDay(now) / 60) / 60.0;
  let left = elapsed;
  while (left > 1e-9) {
    const isOpen = left <= openFor;
    const step = isOpen ? Math.min(left, 1.0) : Math.min(left - openFor, 1.0);
    const at = (((clock - left) % 24) + 24) % 24;
    const daytime = DRIFT_START_HOUR <= at && at < DRIFT_END_HOUR;
    let towardF: number;
    if (isOpen) towardF = outdoorF;
    else if (daytime) towardF = Math.max(typedF, outdoorF);
    else towardF = Math.max(estimateF, outdoorF);
    const alpha = isOpen ? DEFAULT_OPEN_ALPHA_PER_HR : DEFAULT_CLOSED_ALPHA_PER_HR;
    estimateF = towardF + (estimateF - towardF) * Math.exp(-alpha * step);
    estimateF = Math.min(typedF, estimateF);
    left -= step;
  }
  return { temperature_f: estimateF, at: now, typed_f: typedF, typed_at: typedAt };
}

/** [°F, whether that is an estimate] to give `decide`: the reading as typed
 * until the estimate has clearly moved away from it. */
export function indoorToUse(estimate: IndoorEstimate): [number, boolean] {
  if (Math.abs(estimate.temperature_f - estimate.typed_f) < ESTIMATE_MOVED_F) {
    return [estimate.typed_f, false];
  }
  return [estimate.temperature_f, true];
}

/** The first `leave_at` later than `after` and no later than `until`. */
export function firstLeaveBetween(
  after: LocalTime,
  until: LocalTime,
  schedule: DailySchedule,
): LocalTime | null {
  let day = after;
  for (let i = 0; i < MAX_LEAVE_SCAN_DAYS; i++) {
    if (dayNumber(day) > dayNumber(until)) break;
    const leaveAt = leaveTimeOn(day, schedule);
    if (leaveAt !== null && after.epoch < leaveAt.epoch && leaveAt.epoch <= until.epoch) {
      return leaveAt;
    }
    day = addSeconds(day, SECONDS_PER_DAY);
  }
  return null;
}

/**
 * Decide whether `decision` is worth a notification, and what the user will
 * have been told afterwards. Pure: returns [notify, new state].
 * The rules are spelled out on the Python `advance()`.
 */
export function advance(
  rec: Decision,
  state: WindowState | null,
  now: LocalTime,
  options: { schedule?: DailySchedule | null; prefs?: Prefs | null } = {},
): [boolean, WindowState] {
  const schedule = options.schedule ?? defaultSchedule();
  const prefs = options.prefs ?? defaultPrefs();
  let current: WindowState = state ?? emptyWindowState();

  if (rec.cause === "no_forecast") return [false, current];

  if (current.last_action === "open" && current.last_action_at !== null) {
    // Did a leave time pass since the windows were opened?
    const leftAt = firstLeaveBetween(current.opens_at ?? current.last_action_at, now, schedule);
    if (leftAt !== null) {
      current = {
        ...emptyWindowState(), last_action: "close", last_action_at: leftAt, away_since: leftAt,
      };
    }
  }

  if (current.away_since !== null) {
    if (rec.action === "open" && now.epoch < homeAgainAt(current.away_since).epoch) {
      return [false, current];
    }
    current = { ...current, away_since: null };
  }

  if (openingIsAhead(current, now)) return [false, current];

  if (rec.action === "open") {
    if (isQuietHours(now, prefs)) return [false, current];
    const start = rec.open_at !== null && rec.open_at.epoch > now.epoch ? rec.open_at : now;
    const opensAt = start.epoch - now.epoch > OPEN_SOON_MINUTES * 60 ? start : null;
    if (current.last_action === "open") {
      const alreadyOpen = current.open_windows;
      const more = rec.eligible_windows.filter((w) => !alreadyOpen.includes(w));
      const worthIt =
        rec.close_at === null || rec.close_at.epoch - now.epoch >= MIN_USEFUL_OPEN_MINUTES * 60;
      if (more.length === 0 || opensAt !== null || !worthIt) return [false, current];
      return [
        true,
        {
          ...current,
          open_windows: [...alreadyOpen, ...more],
          last_close_cause: null,
          last_close_at: null,
        },
      ];
    }
    if (outForTheDay(start, schedule)) return [false, current];
    return [
      true,
      {
        ...emptyWindowState(),
        last_action: "open",
        last_action_at: now,
        open_windows: [...rec.eligible_windows],
        opens_at: opensAt,
      },
    ];
  }

  if (rec.action === "close") {
    if (current.last_action !== "open") return [false, current];
    if (rec.eligible_windows.length > 0) {
      const closing = rec.eligible_windows.filter((w) => current.open_windows.includes(w));
      if (closing.length === 0) return [false, current];
      const remaining = current.open_windows.filter((w) => !closing.includes(w));
      if (remaining.length > 0) {
        return [
          true,
          {
            ...current, open_windows: remaining,
            last_close_cause: rec.cause, last_close_at: now,
          },
        ];
      }
    } else if (ROUTINE_CLOSE_CAUSES.includes(rec.cause) && aboutToLeave(now, schedule)) {
      return [false, current];
    }
    return [
      true,
      {
        ...emptyWindowState(),
        last_action: "close",
        last_action_at: now,
        last_close_cause: rec.cause,
        last_close_at: now,
      },
    ];
  }

  return [false, current];
}

/**
 * `rec` cut down to what is new to the user, for the notification.
 *
 * `before` and `after` are the states either side of `advance`. Someone whose
 * bathroom window is open and who can now open the bedroom too should read
 * "Open: Bedroom", not "Open the windows".
 */
export function newsIn(rec: Decision, before: WindowState, after: WindowState): Decision {
  const addedTo =
    rec.action === "open" &&
    before.last_action === "open" &&
    after.last_action === "open" &&
    sameInstant(before.last_action_at, after.last_action_at);
  if (!addedTo) return rec;
  const more = after.open_windows.filter((w) => !before.open_windows.includes(w));
  return { ...rec, eligible_windows: more };
}

/**
 * The [title, body] to show for a decision. Titles are verbs.
 *
 * An OPEN can be issued up to `OPEN_LOOKAHEAD_HOURS` ahead. Pass `now` and
 * the title says when: "Open the windows at 23:00".
 */
export function formatNotification(
  rec: Decision,
  windows: readonly Window[] = [],
  now: LocalTime | null = null,
): [string, string] {
  const names = new Map(windows.map((w) => [w.id, w.name]));
  const listed = rec.eligible_windows.map((w) => names.get(w) ?? w).join(", ");
  const coversAll = rec.eligible_windows.length >= names.size;
  if (rec.action === "open") {
    const later =
      now !== null && rec.open_at !== null && rec.open_at.epoch - now.epoch > OPEN_SOON_MINUTES * 60;
    let title: string;
    if (coversAll || !listed) {
      title = "Open the windows";
      if (later && rec.open_at !== null) title += ` at ${clockText(rec.open_at)}`;
    } else if (later && rec.open_at !== null) {
      title = `Open at ${clockText(rec.open_at)}: ${listed}`;
    } else {
      title = `Open: ${listed}`;
    }
    return [title, [rec.reason, ...rec.warnings].join(" ")];
  }
  if (rec.action === "close") {
    const title = coversAll || !listed ? "Close the windows" : `Close: ${listed}`;
    return [title, rec.reason];
  }
  if (rec.action === "summary") return ["Missed some free cooling", rec.reason];
  return ["Keep the windows closed", rec.reason];
}

/** Build a 'you missed a cooling window' summary. Null when nothing notable. */
export function summarizeMissedOpportunity(
  forecast: readonly HourlyForecast[],
  indoorTempF: number,
  prefs: Prefs,
  targetF: number,
  warnings: WarningPrefs,
  gating: Gating | null = null,
): Decision | null {
  const coolHours = forecast.filter((h) =>
    hourPassesOpenCriteria(h, indoorTempF, prefs, targetF, warnings, gating),
  );
  let coolest = coolHours[0];
  if (coolest === undefined) return null;
  for (const h of coolHours) {
    if (h.temperature_f < coolest.temperature_f) coolest = h;
  }
  const delta = indoorTempF - coolest.temperature_f;
  return decision(
    "summary", [], coolest.timestamp, null,
    `Overnight low ${fmt1(coolest.temperature_f)}°F at ` +
      `${clockText(coolest.timestamp)} — ${fmt1(delta)}°F of free cooling ` +
      "if windows had been open.",
    { cause: "missed" },
  );
}

export interface TimelineOptions {
  windows?: readonly Window[];
  prefs?: Prefs | null;
  comfort_floor?: ComfortFloor | null;
  warnings?: WarningPrefs | null;
  windows_open_now?: boolean;
  closed_for?: string | null;
  alpha_open_per_hr?: number;
  alpha_closed_per_hr?: number;
}

/** Project the plan across the forecast, hour by hour, for charts. */
export function projectTimeline(
  schedule: DailySchedule | null,
  indoor: number,
  outdoor: readonly HourlyForecast[],
  gating: Gating | null = null,
  options: TimelineOptions = {},
): TimelinePoint[] {
  const sched = schedule ?? defaultSchedule();
  const gate = gating ?? defaultGating();
  const prefs = options.prefs ?? defaultPrefs();
  const comfortFloor = options.comfort_floor ?? defaultComfortFloor();
  const warnings = options.warnings ?? defaultWarnings();
  const windows = [...(options.windows ?? [])];
  const alphaOpen = options.alpha_open_per_hr ?? DEFAULT_OPEN_ALPHA_PER_HR;
  const alphaClosed = options.alpha_closed_per_hr ?? DEFAULT_CLOSED_ALPHA_PER_HR;
  const sectorPerWindow = windows.some((w) => w.on_bad_wind_sector);
  const sectorGlobal = warnings.bad_wind_sector_deg !== null && !sectorPerWindow;

  const points: TimelinePoint[] = [];
  let curT = indoor;
  let isOpen = options.windows_open_now ?? false;
  let prevTs: LocalTime | null = null;
  for (const hour of outdoor) {
    if (prevTs !== null) {
      const dtHr = Math.max(0.0, (hour.timestamp.epoch - prevTs.epoch) / 3600.0);
      const alpha = isOpen ? alphaOpen : alphaClosed;
      curT = hour.temperature_f + (curT - hour.temperature_f) * Math.exp(-alpha * dtHr);
    }
    prevTs = hour.timestamp;

    const marginFor = isOpen ? null : (options.closed_for ?? null);
    const hasWindow = windows.some(
      (w) => windowBlocker(w, hour, warnings, sectorPerWindow, marginFor) === null,
    );
    const safe =
      hasWindow &&
      curT > comfortFloor.min_indoor_f &&
      globalBlocker(hour, curT, prefs, warnings, gate, sectorGlobal, isOpen, marginFor) === null;
    if (isOpen) {
      isOpen = safe;
    } else {
      const targetF = targetFor(hour.timestamp, sched);
      isOpen =
        safe &&
        hour.temperature_f <= targetF + USEFUL_DELTA_OVER_TARGET_F &&
        roomToCool(curT, targetF, comfortFloor, prefs);
    }
    points.push({
      timestamp: hour.timestamp, outdoor_f: hour.temperature_f, indoor_f: curT, windows_open: isOpen,
    });
  }
  return points;
}
