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
  wind_direction_deg: number;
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
  open_windows: string[];
  away_since: LocalTime | null;
}

export function emptyWindowState(): WindowState {
  return { last_action: null, last_action_at: null, open_windows: [], away_since: null };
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
function inBadSector(directionDeg: number, sector: [number, number] | null): boolean {
  if (sector === null) return false;
  const [lo, hi] = sector;
  if (lo <= hi) return lo <= directionDeg && directionDeg <= hi;
  return directionDeg >= lo || directionDeg <= hi;
}

/**
 * The reason, if any, that the whole house should be closed during `hour`.
 *
 * `windowsOpen` selects which edge of the hysteresis band applies: to start
 * cooling, outdoor must be `hysteresis_f` cooler than indoor; once the
 * windows are open they stay open until outdoor is no cooler than indoor.
 */
function globalBlocker(
  hour: HourlyForecast,
  indoorTempF: number,
  prefs: Prefs,
  warnings: WarningPrefs,
  gating: Gating,
  sectorGlobal: boolean,
  windowsOpen = false,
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
  if (sectorGlobal && inBadSector(hour.wind_direction_deg, warnings.bad_wind_sector_deg)) {
    return {
      cause: "wind",
      now_text: `Wind is from ${fmt0(hour.wind_direction_deg)}°, inside your blocked sector.`,
      later_text: "wind swings into your blocked sector",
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
    return {
      cause: "warmup",
      now_text:
        `Outdoor warmed to ${fmt1(hour.temperature_f)}°F ` +
        `(threshold ${fmt1(threshold)}°F). Trap the cool air.`,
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
): [string, string] | null {
  if (
    sectorPerWindow &&
    window.on_bad_wind_sector &&
    inBadSector(hour.wind_direction_deg, warnings.bad_wind_sector_deg)
  ) {
    return ["wind", "wind from your blocked direction"];
  }
  if (warnings.warn_on_rain) {
    let rainLimit: number | null;
    if (window.exposure === "exposed") rainLimit = warnings.max_rain_chance_pct;
    else if (window.exposure === "covered") rainLimit = COVERED_RAIN_LIMIT_PCT;
    else rainLimit = null;
    if (rainLimit !== null && hour.rain_chance_pct > rainLimit) {
      return ["rain", `rain chance ${fmt0(hour.rain_chance_pct)}%`];
    }
  }
  if (
    warnings.warn_on_gusts &&
    window.security === "unsecure" &&
    hour.wind_gust_mph > warnings.max_gust_mph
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
): boolean {
  if (hour.temperature_f > targetF + USEFUL_DELTA_OVER_TARGET_F) return false;
  return (
    globalBlocker(
      hour, indoorTempF, prefs, warnings, gating ?? defaultGating(), sectorGlobal, windowsOpen,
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
  targetF: number,
  warnings: WarningPrefs,
  gating: Gating,
  windows: readonly Window[],
  sectorGlobal: boolean,
  sectorPerWindow: boolean,
  windowsOpen = false,
): [number | null, Window[], boolean] {
  let windowsBlocked = false;
  for (let i = 0; i < outdoor.length; i++) {
    const hour = outdoor[i] as HourlyForecast;
    if (
      !hourPassesOpenCriteria(
        hour, indoorTempF, prefs, targetF, warnings, gating, sectorGlobal, windowsOpen,
      )
    ) {
      continue;
    }
    const usable = windows.filter(
      (w) => windowBlocker(w, hour, warnings, sectorPerWindow) === null,
    );
    if (usable.length > 0) return [i, usable, windowsBlocked];
    windowsBlocked = true;
  }
  return [null, [], windowsBlocked];
}

/** When to close after opening at `outdoor[openIdx]`: [time, cause, clause]. */
function findClose(
  outdoor: readonly HourlyForecast[],
  openIdx: number,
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
  const candidates: [LocalTime, string, string][] = [];
  for (const hour of tail.slice(1)) {
    const blocker = globalBlocker(hour, indoorTempF, prefs, warnings, gating, sectorGlobal);
    if (blocker !== null) {
      candidates.push([hour.timestamp, blocker.cause, blocker.later_text]);
      break;
    }
  }
  for (const [ts, predicted] of predictIndoorPath(indoorTempF, tail, alphaPerHr)) {
    if (predicted <= floor.min_indoor_f) {
      candidates.push([
        ts, "comfort_floor", `indoor would hit ${fmt0(floor.min_indoor_f)}°F floor`,
      ]);
      break;
    }
  }
  candidates.push([
    nextLeaveOrWake((tail[0] as HourlyForecast).timestamp, schedule, prefs),
    "morning",
    "morning routine",
  ]);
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

function todaySchedule(now: LocalTime, schedule: DailySchedule): DaySchedule {
  return forWeekday(schedule, weekday(now));
}

export interface DecideOptions {
  windows?: readonly Window[];
  prefs?: Prefs | null;
  comfort_floor?: ComfortFloor | null;
  warnings?: WarningPrefs | null;
  open_windows?: Iterable<string> | null;
  alpha_per_hr?: number;
}

/**
 * Decide whether to open, close, or wait. Pure function.
 *
 * `now` should be on the house's local clock: its weekday picks today's
 * schedule. `outdoor` is the hourly forecast with the current hour first.
 * `open_windows` is the set of window ids the user was last told to open.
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

  const current = outdoor[0];
  if (current === undefined) {
    return decision("wait_until", [], null, null, "No forecast available.", {
      cause: "no_forecast",
    });
  }

  const today = todaySchedule(now, sched);
  const sectorPerWindow = windows.some((w) => w.on_bad_wind_sector);
  const sectorGlobal = warnings.bad_wind_sector_deg !== null && !sectorPerWindow;
  const openIds = new Set(openWindows ?? []);
  const windowsOpen = windows.some((w) => openIds.has(w.id));

  if (indoor <= comfortFloor.min_indoor_f) {
    return decision(
      "close", [], null, now,
      `Indoor ${fmt1(indoor)}°F is at your ${fmt0(comfortFloor.min_indoor_f)}°F ` +
        "comfort floor. Close up to keep the warmth in.",
      { cause: "comfort_floor" },
    );
  }

  const blockerNow = globalBlocker(
    current, indoor, prefs, warnings, gate, sectorGlobal, windowsOpen,
  );
  if (blockerNow !== null && blockerNow.cause === "air_quality") {
    return decision("close", [], null, now, blockerNow.now_text, { cause: blockerNow.cause });
  }

  if (!windowsOpen && !roomToCool(indoor, today.target_f, comfortFloor, prefs)) {
    const reason =
      indoor <= today.target_f
        ? `Indoor ${fmt1(indoor)}°F is already at or below your ${fmt0(today.target_f)}°F target.`
        : `Indoor ${fmt1(indoor)}°F is only ${fmt1(indoor - comfortFloor.min_indoor_f)}°F above your ` +
          `${fmt0(comfortFloor.min_indoor_f)}°F comfort floor.`;
    return decision("wait_until", [], null, null, reason, { cause: "at_target" });
  }

  const partialClose = windowsToClose(openWindows, windows, current, now, warnings, sectorPerWindow);

  const [openIdx, usable, windowsBlocked] = findOpen(
    outdoor, indoor, prefs, today.target_f, warnings, gate,
    windows, sectorGlobal, sectorPerWindow, windowsOpen,
  );
  const lookahead = OPEN_LOOKAHEAD_HOURS * 3600;
  if (openIdx !== null && (outdoor[openIdx] as HourlyForecast).timestamp.epoch - now.epoch <= lookahead) {
    const openHour = outdoor[openIdx] as HourlyForecast;
    const [closeAt, closeCause, closeText] = findClose(
      outdoor, openIdx, indoor, prefs, comfortFloor, sched,
      warnings, gate, sectorGlobal, alphaPerHr,
    );
    // A window that closes the moment it opens isn't an opportunity.
    if (closeAt.epoch > openHour.timestamp.epoch) {
      if (partialClose !== null) return partialClose;
      // A routine close ("it warms up", "you leave") needs no comment;
      // anything else is worth saying why.
      const notes: string[] = [];
      let closeBy: string;
      if (closeCause === "warmup" || closeCause === "morning") {
        closeBy = ` Close by ${clockText(closeAt)}.`;
      } else {
        closeBy = "";
        notes.push(`Close by ${clockText(closeAt)} — ${closeText}.`);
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
      return decision(
        "open",
        usable.map((w) => w.id),
        openHour.timestamp,
        closeAt,
        `Outdoor ${fmt1(openHour.temperature_f)}°F at ` +
          `${clockText(openHour.timestamp)}, indoor ${fmt1(indoor)}°F ` +
          `(target ${fmt0(today.target_f)}°F).${closeBy}`,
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
  if (partialClose !== null) return partialClose;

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
  if (current.temperature_f > today.target_f + USEFUL_DELTA_OVER_TARGET_F) {
    return decision(
      "wait_until", [], null, null,
      `Outdoor ${fmt1(current.temperature_f)}°F is cooler than inside but ` +
        `still well above your ${fmt0(today.target_f)}°F target.`,
      { cause: "not_useful" },
    );
  }
  return decision("wait_until", [], null, null, "No worthwhile cooling window right now.", {
    cause: "no_opportunity",
  });
}

/** True on a leave-the-house day while today's `leave_at` is still ahead. */
function beforeLeaveTime(now: LocalTime, schedule: DailySchedule): boolean {
  const today = todaySchedule(now, schedule);
  if (today.leave_at === null || today.home_all_day) return false;
  return now.epoch < atClock(now, today.leave_at).epoch;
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
    if (ROUTINE_CLOSE_CAUSES.includes(rec.cause) && beforeLeaveTime(now, schedule)) return false;
    return true;
  }
  return false;
}

/** The first `leave_at` that fell between the last OPEN and `now`. */
function leaveTimeSinceOpen(
  state: WindowState,
  now: LocalTime,
  schedule: DailySchedule,
): LocalTime | null {
  if (state.last_action !== "open" || state.last_action_at === null) return null;
  let day = state.last_action_at;
  for (let i = 0; i < MAX_LEAVE_SCAN_DAYS; i++) {
    if (dayNumber(day) > dayNumber(now)) break;
    const today = forWeekday(schedule, weekday(day));
    if (today.leave_at !== null && !today.home_all_day) {
      const leaveDt = atClock(day, today.leave_at);
      if (state.last_action_at.epoch < leaveDt.epoch && leaveDt.epoch <= now.epoch) {
        return leaveDt;
      }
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

  const leftAt = leaveTimeSinceOpen(current, now, schedule);
  if (leftAt !== null) {
    current = { last_action: "close", last_action_at: leftAt, open_windows: [], away_since: leftAt };
  }

  if (current.away_since !== null) {
    const held = now.epoch - current.away_since.epoch < AWAY_HOLD_HOURS * 3600;
    if (rec.action === "open" && held) return [false, current];
    current = { ...current, away_since: null };
  }

  const closed = (): WindowState => ({
    last_action: "close", last_action_at: now, open_windows: [], away_since: null,
  });

  if (rec.action === "open") {
    if (current.last_action === "open" || isQuietHours(now, prefs)) return [false, current];
    return [
      true,
      { last_action: "open", last_action_at: now, open_windows: [...rec.eligible_windows], away_since: null },
    ];
  }

  if (rec.action === "close") {
    if (current.last_action !== "open") return [false, current];
    if (rec.eligible_windows.length > 0) {
      const closing = rec.eligible_windows.filter((w) => current.open_windows.includes(w));
      if (closing.length === 0) return [false, current];
      const remaining = current.open_windows.filter((w) => !closing.includes(w));
      if (remaining.length > 0) return [true, { ...current, open_windows: remaining }];
      return [true, closed()];
    }
    if (ROUTINE_CLOSE_CAUSES.includes(rec.cause) && beforeLeaveTime(now, schedule)) {
      return [false, current];
    }
    return [true, closed()];
  }

  return [false, current];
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

    const hasWindow = windows.some(
      (w) => windowBlocker(w, hour, warnings, sectorPerWindow) === null,
    );
    const safe =
      hasWindow &&
      curT > comfortFloor.min_indoor_f &&
      globalBlocker(hour, curT, prefs, warnings, gate, sectorGlobal, isOpen) === null;
    if (isOpen) {
      isOpen = safe;
    } else {
      const targetF = forWeekday(sched, weekday(hour.timestamp)).target_f;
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
