/**
 * The engine's vocabulary — a port of `src/nightcool/models.py`.
 *
 * Plain data, no I/O. Field names and JSON shapes are identical to the
 * Python models and to the preferences document in docs/API.md, so a
 * settings document can move between the two backends unchanged.
 */
import { parseClock } from "./time";

export const WEEKDAY_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"] as const;
export type Weekday = (typeof WEEKDAY_KEYS)[number];

/** How wet a window can get. */
export type Exposure = "exposed" | "covered" | "tiled";
/** Whether a window latches. */
export type Security = "secure" | "unsecure";

export interface DaySchedule {
  target_f: number;
  /** "HH:MM", or null on days you don't leave. */
  leave_at: string | null;
  home_all_day: boolean;
}

export type DailySchedule = Record<Weekday, DaySchedule>;

export interface ComfortFloor {
  min_indoor_f: number;
}

export interface Prefs {
  hysteresis_f: number;
  min_tolerable_outdoor_f: number;
  quiet_hours_start: string;
  quiet_hours_end: string;
}

export interface WarningPrefs {
  warn_on_rain: boolean;
  max_rain_chance_pct: number;
  warn_on_gusts: boolean;
  max_gust_mph: number;
  /** [from°, to°]; wraps around north. */
  bad_wind_sector_deg: [number, number] | null;
}

/** Whole-house gates: conditions under which no window should be open. */
export interface Gating {
  max_dew_point_f: number | null;
  max_aqi: number | null;
}

export interface Window {
  id: string;
  name: string;
  exposure: Exposure;
  security: Security;
  on_bad_wind_sector: boolean;
}

// ---- defaults (the same values the Python models default to) ---------------------

export function defaultDay(overrides: Partial<DaySchedule> = {}): DaySchedule {
  return { target_f: 65.0, leave_at: null, home_all_day: false, ...overrides };
}

/** Python's `DailySchedule()`: weekdays with no leave time, weekends at home. */
export function defaultSchedule(): DailySchedule {
  return {
    mon: defaultDay(), tue: defaultDay(), wed: defaultDay(), thu: defaultDay(),
    fri: defaultDay(), sat: defaultDay({ home_all_day: true }),
    sun: defaultDay({ home_all_day: true }),
  };
}

/** What a new account starts with: 07:30 weekday departures, home at weekends. */
export function starterSchedule(): DailySchedule {
  const weekday = (): DaySchedule => defaultDay({ leave_at: "07:30" });
  const weekend = (): DaySchedule => defaultDay({ home_all_day: true });
  return {
    mon: weekday(), tue: weekday(), wed: weekday(), thu: weekday(), fri: weekday(),
    sat: weekend(), sun: weekend(),
  };
}

export function defaultComfortFloor(): ComfortFloor {
  return { min_indoor_f: 60.0 };
}

export function defaultPrefs(): Prefs {
  return {
    hysteresis_f: 2.5,
    min_tolerable_outdoor_f: 50.0,
    quiet_hours_start: "22:30",
    quiet_hours_end: "06:00",
  };
}

export function defaultWarnings(): WarningPrefs {
  return {
    warn_on_rain: false,
    max_rain_chance_pct: 20.0,
    warn_on_gusts: false,
    max_gust_mph: 18.0,
    bad_wind_sector_deg: null,
  };
}

export function defaultGating(): Gating {
  return { max_dew_point_f: null, max_aqi: null };
}

export function defaultWindows(): Window[] {
  return [
    { id: "all", name: "All windows", exposure: "exposed", security: "secure", on_bad_wind_sector: false },
  ];
}

// ---- validation (the same rules pydantic enforces on the Python side) -----------

/** Raised for input that doesn't validate; `message` is safe to show the user. */
export class ValidationError extends Error {}

type Dict = Record<string, unknown>;

function isDict(value: unknown): value is Dict {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function num(value: unknown, where: string, min?: number, max?: number): number {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    throw new ValidationError(`${where}: must be a number`);
  }
  if (min !== undefined && value < min) throw new ValidationError(`${where}: must be at least ${min}`);
  if (max !== undefined && value > max) throw new ValidationError(`${where}: must be at most ${max}`);
  return value;
}

function nullableNum(value: unknown, where: string, min?: number, max?: number): number | null {
  return value === null || value === undefined ? null : num(value, where, min, max);
}

function bool(value: unknown, where: string): boolean {
  if (typeof value !== "boolean") throw new ValidationError(`${where}: must be true or false`);
  return value;
}

function clock(value: unknown, where: string): string {
  if (typeof value !== "string") throw new ValidationError(`${where}: must be a time like "07:30"`);
  let seconds: number;
  try {
    seconds = parseClock(value);
  } catch {
    throw new ValidationError(`${where}: must be a time like "07:30"`);
  }
  const hh = String(Math.floor(seconds / 3600)).padStart(2, "0");
  const mm = String(Math.floor((seconds % 3600) / 60)).padStart(2, "0");
  return `${hh}:${mm}`;
}

function oneOf<T extends string>(value: unknown, options: readonly T[], where: string): T {
  if (typeof value !== "string" || !options.includes(value as T)) {
    throw new ValidationError(`${where}: must be one of ${options.join(", ")}`);
  }
  return value as T;
}

function merged(base: object, patch: unknown, where: string): Dict {
  if (!isDict(patch)) throw new ValidationError(`${where}: must be an object`);
  return { ...(base as Dict), ...patch };
}

export function parseDay(base: DaySchedule, patch: unknown, where: string): DaySchedule {
  const raw = merged(base, patch, where);
  const home = bool(raw.home_all_day, `${where}.home_all_day`);
  const leave = raw.leave_at === null || raw.leave_at === undefined || raw.leave_at === ""
    ? null
    : clock(raw.leave_at, `${where}.leave_at`);
  return {
    target_f: num(raw.target_f, `${where}.target_f`, 40, 100),
    // A day at home has no departure to plan around.
    leave_at: home ? null : leave,
    home_all_day: home,
  };
}

export function parseSchedule(base: DailySchedule, patch: unknown): DailySchedule {
  if (!isDict(patch)) throw new ValidationError("schedule: must be an object");
  const out = { ...base };
  for (const [day, value] of Object.entries(patch)) {
    if (!(WEEKDAY_KEYS as readonly string[]).includes(day)) {
      throw new ValidationError(`unknown day '${day}'`);
    }
    out[day as Weekday] = parseDay(base[day as Weekday], value, `schedule.${day}`);
  }
  return out;
}

export function parseComfortFloor(base: ComfortFloor, patch: unknown): ComfortFloor {
  const raw = merged(base, patch, "comfort_floor");
  return { min_indoor_f: num(raw.min_indoor_f, "comfort_floor.min_indoor_f", 0, 100) };
}

export function parsePrefs(base: Prefs, patch: unknown): Prefs {
  const raw = merged(base, patch, "prefs");
  return {
    hysteresis_f: num(raw.hysteresis_f, "prefs.hysteresis_f", 0, 30),
    min_tolerable_outdoor_f: num(raw.min_tolerable_outdoor_f, "prefs.min_tolerable_outdoor_f", -40, 100),
    quiet_hours_start: clock(raw.quiet_hours_start, "prefs.quiet_hours_start"),
    quiet_hours_end: clock(raw.quiet_hours_end, "prefs.quiet_hours_end"),
  };
}

export function parseWarnings(base: WarningPrefs, patch: unknown): WarningPrefs {
  const raw = merged(base, patch, "warnings");
  let sector: [number, number] | null = null;
  if (raw.bad_wind_sector_deg !== null && raw.bad_wind_sector_deg !== undefined) {
    const value = raw.bad_wind_sector_deg;
    if (!Array.isArray(value) || value.length !== 2) {
      throw new ValidationError("warnings.bad_wind_sector_deg: must be [from, to] in degrees");
    }
    const lo = num(value[0], "warnings.bad_wind_sector_deg", 0);
    const hi = num(value[1], "warnings.bad_wind_sector_deg", 0);
    if (lo >= 360 || hi >= 360) {
      throw new ValidationError("warnings.bad_wind_sector_deg: values must be in [0, 360)");
    }
    sector = [lo, hi];
  }
  return {
    warn_on_rain: bool(raw.warn_on_rain, "warnings.warn_on_rain"),
    max_rain_chance_pct: num(raw.max_rain_chance_pct, "warnings.max_rain_chance_pct", 0, 100),
    warn_on_gusts: bool(raw.warn_on_gusts, "warnings.warn_on_gusts"),
    max_gust_mph: num(raw.max_gust_mph, "warnings.max_gust_mph", 0),
    bad_wind_sector_deg: sector,
  };
}

export function parseGating(base: Gating, patch: unknown): Gating {
  const raw = merged(base, patch, "gating");
  return {
    max_dew_point_f: nullableNum(raw.max_dew_point_f, "gating.max_dew_point_f", -40, 100),
    max_aqi: nullableNum(raw.max_aqi, "gating.max_aqi", 0, 500),
  };
}

const EXPOSURES = ["exposed", "covered", "tiled"] as const;
const SECURITIES = ["secure", "unsecure"] as const;
export const MAX_WINDOWS = 40;

export function parseWindows(value: unknown): Window[] {
  if (!Array.isArray(value)) throw new ValidationError("windows: must be a list");
  if (value.length > MAX_WINDOWS) throw new ValidationError(`windows: at most ${MAX_WINDOWS}`);
  const seen = new Set<string>();
  return value.map((raw, i) => {
    const where = `windows.${i}`;
    if (!isDict(raw)) throw new ValidationError(`${where}: must be an object`);
    if (typeof raw.id !== "string" || !raw.id || raw.id.length > 64) {
      throw new ValidationError(`${where}.id: must be a short, non-empty string`);
    }
    if (typeof raw.name !== "string" || !raw.name || raw.name.length > 80) {
      throw new ValidationError(`${where}.name: must be a short, non-empty string`);
    }
    if (seen.has(raw.id)) throw new ValidationError("windows: window ids must be unique");
    seen.add(raw.id);
    return {
      id: raw.id,
      name: raw.name,
      exposure: oneOf(raw.exposure ?? "exposed", EXPOSURES, `${where}.exposure`),
      security: oneOf(raw.security ?? "secure", SECURITIES, `${where}.security`),
      on_bad_wind_sector: bool(raw.on_bad_wind_sector ?? false, `${where}.on_bad_wind_sector`),
    };
  });
}
