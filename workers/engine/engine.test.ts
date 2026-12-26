/**
 * Parity with the Python engine.
 *
 * Every case in tests/fixtures/engine_corpus.json was produced by
 * `src/nightcool/engine.py`; this port has to give the same answer for each
 * one. See tests/corpus.py for how the corpus is built.
 */
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

import {
  advance,
  decide,
  emptyWindowState,
  formatNotification,
  indoorToUse,
  isQuietHours,
  newsIn,
  predictIndoorPath,
  projectTimeline,
  recentCloseCause,
  shouldNotify,
  summarizeMissedOpportunity,
  trackIndoor,
  windowsOpenNow,
  type Decision,
  type HourlyForecast,
  type WindowState,
} from "./engine";
import { fmt0, fmt1 } from "./format";
import {
  defaultPrefs,
  defaultSchedule,
  defaultWarnings,
  parseDay,
  parseGating,
  parsePrefs,
  parseSchedule,
  parseWarnings,
  parseWindows,
  starterSchedule,
  ValidationError,
} from "./models";
import { applyPreset, matchingPreset, PRESETS } from "./presets";
import {
  atClock,
  clockText,
  dayNumber,
  isValidTimeZone,
  localTimeIn,
  offsetIn,
  parseClock,
  parseIso,
  toIso,
  weekday,
  type LocalTime,
} from "./time";

const here = dirname(fileURLToPath(import.meta.url));
const fixture = (name: string): string =>
  readFileSync(resolve(here, "../../tests/fixtures", name), "utf8");

interface Case {
  name: string;
  kind: "decide" | "advance" | "timeline" | "format" | "indoor";
  input: any;
  expected: any;
}

const corpus: Case[] = JSON.parse(fixture("engine_corpus.json"));

/** Floats that come out of exp() may differ in the last bit between runtimes. */
function expectDecision(actual: Decision, expected: any): void {
  const { expected_indoor_f: actualIndoor, ...rest } = actual;
  const { expected_indoor_f: expectedIndoor, ...expectedRest } = expected;
  expect(rest).toEqual(expectedRest);
  if (expectedIndoor === null) expect(actualIndoor).toBeNull();
  else expect(actualIndoor).toBeCloseTo(expectedIndoor, 9);
}

function run(c: Case): void {
  const i = c.input;
  if (c.kind === "decide") {
    const result = decide(i.now, i.schedule, i.indoor, i.outdoor, i.gating, {
      windows: i.windows,
      prefs: i.prefs,
      comfort_floor: i.comfort_floor,
      warnings: i.warnings,
      open_windows: i.open_windows,
      closed_for: i.closed_for,
      indoor_is_estimate: i.indoor_is_estimate,
    });
    expectDecision(result, c.expected);
  } else if (c.kind === "advance") {
    const [notify, state] = advance(i.decision, i.state, i.now, {
      schedule: i.schedule,
      prefs: i.prefs,
    });
    expect({
      notify,
      state,
      news: newsIn(i.decision, i.state, state).eligible_windows,
      open_now: windowsOpenNow(state, i.now),
      closed_for: recentCloseCause(state, i.now),
    }).toEqual(c.expected);
  } else if (c.kind === "indoor") {
    const estimate = trackIndoor(i.previous, i.typed_f, i.typed_at, i.state, i.now, i.outdoor_f);
    const [useF, isEstimate] = indoorToUse(estimate);
    const { temperature_f: wantF, ...rest } = c.expected.estimate;
    const { temperature_f: gotF, ...gotRest } = estimate;
    expect(gotRest).toEqual(rest);
    expect(gotF).toBeCloseTo(wantF, 9);
    expect(isEstimate).toBe(c.expected.is_estimate);
    expect(useF).toBeCloseTo(c.expected.use_f, 9);
  } else if (c.kind === "timeline") {
    const points = projectTimeline(i.schedule, i.indoor, i.outdoor, i.gating, {
      windows: i.windows,
      prefs: i.prefs,
      comfort_floor: i.comfort_floor,
      warnings: i.warnings,
      windows_open_now: i.windows_open_now,
      closed_for: i.closed_for,
    });
    expect(points.length).toBe(c.expected.length);
    points.forEach((p, n) => {
      const want = c.expected[n];
      expect(p.timestamp).toEqual(want.timestamp);
      expect(p.outdoor_f).toBe(want.outdoor_f);
      expect(p.windows_open).toBe(want.windows_open);
      expect(p.indoor_f).toBeCloseTo(want.indoor_f, 9);
    });
  } else {
    const [title, body] = formatNotification(i.decision, i.windows, i.now ?? null);
    expect({ title, body }).toEqual(c.expected);
  }
}

describe("parity with the Python engine", () => {
  it("has a corpus worth running", () => {
    expect(corpus.length).toBeGreaterThan(300);
    expect(new Set(corpus.map((c) => c.kind))).toEqual(
      new Set(["decide", "advance", "timeline", "format", "indoor"]),
    );
  });

  for (const kind of ["decide", "advance", "timeline", "format", "indoor"] as const) {
    describe(kind, () => {
      for (const c of corpus.filter((x) => x.kind === kind)) {
        it(c.name, () => run(c));
      }
    });
  }
});

describe("number formatting matches Python", () => {
  it("rounds exact ties half to even, like f'{x:.0f}'", () => {
    expect(fmt0(62.5)).toBe("62");
    expect(fmt0(63.5)).toBe("64");
    expect(fmt0(0.5)).toBe("0");
    expect(fmt0(1.5)).toBe("2");
    expect(fmt0(-0.5)).toBe("-0");
    expect(fmt0(-2.5)).toBe("-2");
    expect(fmt0(150)).toBe("150");
    expect(fmt0(66.4)).toBe("66");
    expect(fmt0(66.6)).toBe("67");
  });

  it("rounds exact ties half to even, like f'{x:.1f}'", () => {
    expect(fmt1(62.25)).toBe("62.2");
    expect(fmt1(62.75)).toBe("62.8");
    expect(fmt1(0.25)).toBe("0.2");
    expect(fmt1(-62.25)).toBe("-62.2");
    expect(fmt1(9.75)).toBe("9.8");
    expect(fmt1(9.95)).toBe("9.9"); // Not a tie: 9.95 is really 9.949999…
    expect(fmt1(62)).toBe("62.0");
    expect(fmt1(71.04)).toBe("71.0");
    expect(fmt1(-0.04)).toBe("-0.0");
  });
});

describe("local time arithmetic", () => {
  // 2024-06-15T20:00:00-06:00, a Saturday.
  const sat: LocalTime = { epoch: 1718503200, offset: -360 };

  it("knows the weekday on the local clock (Monday = 0)", () => {
    expect(weekday(sat)).toBe(5);
    // 23:30 local on Saturday is already Sunday in UTC.
    expect(weekday({ epoch: sat.epoch + 3.5 * 3600, offset: -360 })).toBe(5);
    expect(weekday({ epoch: sat.epoch + 3.5 * 3600, offset: 0 })).toBe(6);
    expect(weekday({ epoch: 0, offset: 0 })).toBe(3);
  });

  it("replaces the clock time on the same local date", () => {
    const at = atClock(sat, "07:30");
    expect(clockText(at)).toBe("07:30");
    expect(dayNumber(at)).toBe(dayNumber(sat));
    expect(at.epoch).toBe(sat.epoch - 12.5 * 3600);
    expect(clockText(atClock(sat, "07:30:45"))).toBe("07:30");
  });

  it("parses clock strings and rejects nonsense", () => {
    expect(parseClock("06:00")).toBe(21600);
    expect(parseClock("22:30:00")).toBe(81000);
    expect(() => parseClock("25:00")).toThrow();
    expect(() => parseClock("soon")).toThrow();
  });

  it("round-trips ISO timestamps with their offset", () => {
    expect(parseIso("2024-06-15T20:00:00-06:00")).toEqual(sat);
    expect(toIso(sat)).toBe("2024-06-15T20:00:00-06:00");
    expect(parseIso("2024-06-16T02:00:00Z")).toEqual({ epoch: sat.epoch, offset: 0 });
    expect(toIso({ epoch: sat.epoch, offset: 330 })).toBe("2024-06-16T07:30:00+05:30");
    expect(() => parseIso("yesterday")).toThrow();
  });

  it("finds a zone's offset on either side of daylight saving", () => {
    expect(offsetIn(sat.epoch, "America/Denver")).toBe(-360);
    expect(offsetIn(Date.UTC(2024, 0, 15) / 1000, "America/Denver")).toBe(-420);
    expect(offsetIn(sat.epoch, "Asia/Kolkata")).toBe(330);
    expect(localTimeIn(sat.epoch, "America/Denver")).toEqual(sat);
    expect(isValidTimeZone("America/Denver")).toBe(true);
    expect(isValidTimeZone("Mars/Olympus_Mons")).toBe(false);
  });
});

describe("the rest of the engine's surface", () => {
  const base: LocalTime = { epoch: 1718503200, offset: 0 };
  const hour = (n: number, temp: number): HourlyForecast => ({
    timestamp: { epoch: base.epoch + n * 3600, offset: 0 },
    temperature_f: temp,
    wind_speed_mph: 5,
    wind_gust_mph: 5,
    wind_direction_deg: 270,
    rain_chance_pct: 0,
    dew_point_f: null,
    aqi: null,
  });

  it("works with nothing but the five core arguments", () => {
    const forecast = Array.from({ length: 12 }, (_, n) => hour(n, 62));
    const windows = parseWindows([{ id: "w", name: "W" }]);
    const d = decide(base, null, 71, forecast, null, { windows });
    expect(d.action).toBe("open");
    expect(d.eligible_windows).toEqual(["w"]);
    expect(decide(base, null, 71, []).cause).toBe("no_forecast");
  });

  it("summarizes a missed cooling window", () => {
    const temps = [72, 70, 65, 60, 58, 60, 65, 68];
    const forecast = temps.map((t, n) => hour(n, t));
    const summary = summarizeMissedOpportunity(forecast, 75, defaultPrefs(), 65, defaultWarnings());
    expect(summary?.action).toBe("summary");
    expect(summary?.reason).toContain("58.0°F");
    const hot = Array.from({ length: 8 }, (_, n) => hour(n, 80));
    expect(summarizeMissedOpportunity(hot, 75, defaultPrefs(), 65, defaultWarnings())).toBeNull();
  });

  it("applies the simple notify rules", () => {
    const open: Decision = {
      action: "open", eligible_windows: ["w"], open_at: base, close_at: null,
      reason: "", warnings: [], cause: "cooling", expected_indoor_f: null,
    };
    const afternoon: LocalTime = { epoch: base.epoch - 6 * 3600, offset: 0 };
    expect(shouldNotify(open, null, afternoon)).toBe(true);
    expect(shouldNotify(open, "open", afternoon)).toBe(false);
    const night: LocalTime = { epoch: base.epoch + 3.5 * 3600, offset: 0 };
    expect(isQuietHours(night, defaultPrefs())).toBe(true);
    expect(shouldNotify(open, null, night)).toBe(false);
    expect(shouldNotify({ ...open, action: "close" }, "open", night)).toBe(true);
    expect(shouldNotify({ ...open, action: "wait_until" }, "open", afternoon)).toBe(false);
    expect(predictIndoorPath(70, [])).toEqual([]);
    const state: WindowState | null = null;
    expect(advance(open, state, afternoon)[0]).toBe(true);
    expect(advance(open, emptyWindowState(), afternoon)[0]).toBe(true);
  });
});

describe("presets and validation", () => {
  it("has the same preset table as the Python side", () => {
    expect(PRESETS).toEqual(JSON.parse(fixture("presets.json")));
  });

  it("applies a preset and recognises it again", () => {
    const start = starterSchedule();
    const applied = applyPreset("cool_sleeper", start, { min_indoor_f: 60 }, defaultPrefs());
    expect(applied.schedule.mon).toEqual({ target_f: 65, leave_at: "07:30", home_all_day: false });
    expect(applied.comfort_floor.min_indoor_f).toBe(62);
    expect(applied.prefs.min_tolerable_outdoor_f).toBe(48);
    expect(matchingPreset(applied.schedule, applied.comfort_floor, applied.prefs)).toBe("cool_sleeper");
    const custom = applyPreset("custom", start, { min_indoor_f: 60 }, defaultPrefs());
    expect(custom.schedule).toBe(start);
    const edited = parseSchedule(applied.schedule, { mon: { target_f: 66 } });
    expect(matchingPreset(edited, applied.comfort_floor, applied.prefs)).toBe("custom");
    expect(() => applyPreset("toString", start, { min_indoor_f: 60 }, defaultPrefs())).toThrow();
  });

  it("validates the way the Python models do", () => {
    const day = defaultSchedule().mon;
    expect(parseDay(day, { leave_at: "7:30", home_all_day: false }, "d").leave_at).toBe("07:30");
    expect(parseDay(day, { leave_at: "07:30", home_all_day: true }, "d").leave_at).toBeNull();
    expect(() => parseDay(day, { target_f: 500 }, "d")).toThrow(ValidationError);
    expect(() => parseSchedule(defaultSchedule(), { funday: {} })).toThrow("unknown day 'funday'");
    expect(() => parsePrefs(defaultPrefs(), { hysteresis_f: -1 })).toThrow(ValidationError);
    expect(() => parsePrefs(defaultPrefs(), { quiet_hours_start: "late" })).toThrow(ValidationError);
    expect(parseWarnings(defaultWarnings(), { bad_wind_sector_deg: [350, 10] }).bad_wind_sector_deg)
      .toEqual([350, 10]);
    expect(() => parseWarnings(defaultWarnings(), { bad_wind_sector_deg: [0, 360] }))
      .toThrow("[0, 360)");
    expect(() => parseWarnings(defaultWarnings(), { max_rain_chance_pct: 140 })).toThrow();
    expect(parseGating({ max_dew_point_f: null, max_aqi: null }, { max_aqi: 100 }).max_aqi).toBe(100);
    expect(() => parseGating({ max_dew_point_f: null, max_aqi: null }, { max_aqi: 900 })).toThrow();
    expect(() => parseWindows([{ id: "a", name: "A" }, { id: "a", name: "B" }])).toThrow("unique");
    expect(() => parseWindows([{ id: "a", name: "A", exposure: "soggy" }])).toThrow();
    expect(parseWindows([{ id: "a", name: "A" }])[0]).toEqual({
      id: "a", name: "A", exposure: "exposed", security: "secure", on_bad_wind_sector: false,
    });
  });
});
