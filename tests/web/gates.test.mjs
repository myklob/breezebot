// The dashboard's headline and reasoning chips. Run with: node --test tests/web/
import assert from "node:assert/strict";
import { test } from "node:test";

import { headline, historyTitles, indoorNow, inSector, opensLater, reasoningChips, windowsOpenNow } from "../../src/nightcool/web/static/js/gates.js";

const TZ = "America/Denver";
const NOW = "2026-07-14T21:14:00-06:00";

function status(decision, extra = {}) {
  return {
    now: NOW,
    timezone: TZ,
    indoor: { temperature_f: 76 },
    outdoor: { ts: "2026-07-14T21:00:00-06:00", temp_f: 64, dew_point_f: 51, wind_mph: 6, gust_mph: 11, wind_dir_deg: 290, rain_pct: 4, aqi: 28 },
    today: { target_f: 68 },
    forecast: [
      { ts: "2026-07-14T21:00:00-06:00", temp_f: 64 },
      { ts: "2026-07-14T22:00:00-06:00", temp_f: 61 },
    ],
    windows_state: { last_action: null },
    decision: { title: "Open the windows", reason: "", warnings: [], ...decision },
    ...extra,
  };
}

const prefs = (over = {}) => ({
  prefs: { hysteresis_f: 2.5, min_tolerable_outdoor_f: 55 },
  warnings: { warn_on_rain: false, max_rain_chance_pct: 20, warn_on_gusts: false, max_gust_mph: 18, bad_wind_sector_deg: null },
  gating: { max_dew_point_f: null, max_aqi: null },
  ...over,
});

test("open, with the windows shut, is an action to take now", () => {
  const head = headline(status({ action: "open", cause: "cooling", open_at: "2026-07-14T21:00:00-06:00", reason: "Close by 07:30." }));
  assert.equal(head.title, "Open the windows");
  assert.equal(head.eyebrow, "Action now");
  assert.equal(head.urgent, true);
  assert.equal(head.tone, "open");
  assert.equal(head.reason, "Close by 7:30 AM.");
});

test("open for an hour that hasn't started says when, without urgency", () => {
  const s = status({ action: "open", cause: "cooling", open_at: "2026-07-14T22:00:00-06:00" });
  assert.equal(opensLater(s), true);
  const head = headline(s);
  assert.equal(head.title, "Open the windows at 10:00 PM");
  assert.equal(head.eyebrow, "Coming up");
  assert.equal(head.urgent, false);
});

test("an opening a few minutes away still counts as now", () => {
  const s = status({ action: "open", cause: "cooling", open_at: "2026-07-14T21:20:00-06:00" });
  assert.equal(opensLater(s), false);
  assert.equal(headline(s).urgent, true);
});

test("after 'open at 10 PM' the windows count as shut until 10", () => {
  const told = { last_action: "open", opens_at: "2026-07-14T22:00:00-06:00" };
  const s = status({ action: "open", cause: "cooling", open_at: "2026-07-14T22:00:00-06:00" }, { windows_state: told });
  assert.equal(windowsOpenNow(s), false);
  assert.equal(headline(s).title, "Open the windows at 10:00 PM");
  // If the cool air won't come after all, they are not "open" to be closed.
  assert.equal(headline(status({ action: "close", cause: "wind" }, { windows_state: told })).title, "Keep the windows closed");
  // Shut windows need a real difference to be worth opening: 75° against 76° isn't one.
  const warm = status({ action: "wait_until", cause: "not_yet" }, { windows_state: told });
  warm.outdoor.temp_f = 75;
  assert.equal(reasoningChips(warm, prefs())[0].state, "bad");

  const later = { ...s, now: "2026-07-14T22:01:00-06:00" };
  assert.equal(windowsOpenNow(later), true);
  assert.equal(headline(later).title, "Leave the windows open");
});

test("an open that comes sooner than announced is an action to take now", () => {
  const told = { last_action: "open", opens_at: "2026-07-14T22:00:00-06:00" };
  const head = headline(status({ action: "open", cause: "cooling", open_at: "2026-07-14T21:00:00-06:00" }, { windows_state: told }));
  assert.equal(head.title, "Open the windows");
  assert.equal(head.urgent, true);
});

test("the chips use the temperatures the advice was based on", () => {
  // Typed in at 76° hours ago, and the house has cooled since.
  const s = status({ action: "open", cause: "cooling" }, { indoor: { temperature_f: 76, estimate_f: 71.6 }, target_f: 70 });
  assert.deepEqual(indoorNow(s), { f: 71.6, estimated: true });
  const labels = reasoningChips(s, prefs()).map((chip) => chip.label);
  assert.equal(labels[0], "64° outside, about 72° inside");
  // The target for the morning ahead, not the one for the day that's ending (68°).
  assert.equal(labels[1], "1.5° above target");

  // A reading that hasn't moved, or that a sensor took, is just a reading.
  assert.deepEqual(indoorNow(status({}, { indoor: { temperature_f: 76, estimate_f: 75.8 } })), { f: 75.8, estimated: false });
  assert.deepEqual(indoorNow(status({}, { indoor: { temperature_f: 76, estimate_f: null } })), { f: 76, estimated: false });
});

test("open, with the windows already open, is not a new instruction", () => {
  const head = headline(status({ action: "open", cause: "cooling" }, { windows_state: { last_action: "open" } }));
  assert.equal(head.title, "Leave the windows open");
  assert.equal(head.urgent, false);
});

test("close only shouts when the windows are actually open", () => {
  const open = headline(status({ action: "close", cause: "warmup", title: "Close the windows" }, { windows_state: { last_action: "open" } }));
  assert.equal(open.title, "Close the windows");
  assert.equal(open.urgent, true);
  assert.equal(open.tone, "close");

  const shut = headline(status({ action: "close", cause: "warmup", title: "Close the windows" }));
  assert.equal(shut.title, "Keep the windows closed");
  assert.equal(shut.urgent, false);
  assert.equal(shut.tone, "quiet");

  // Smoke outside is worth a warmer colour even with the windows shut.
  assert.equal(headline(status({ action: "close", cause: "air_quality" })).tone, "close");
});

test("a partial close names the windows the engine named", () => {
  const head = headline(status({ action: "close", cause: "rain", title: "Close: Bedroom" }, { windows_state: { last_action: "open" } }));
  assert.equal(head.title, "Close: Bedroom");
});

test("waiting states", () => {
  assert.equal(headline(status({ action: "wait_until", cause: "not_yet", open_at: "2026-07-15T01:00:00-06:00" })).title, "Open at 1:00 AM");
  assert.equal(headline(status({ action: "wait_until", cause: "no_forecast" })).tone, "problem");
  assert.equal(headline(status({ action: "wait_until", cause: "no_windows" })).title, "Add a window");
  assert.equal(headline(status({ action: "wait_until", cause: "windows_blocked" })).title, "Keep the windows closed");
  assert.equal(headline(status({ action: "wait_until", cause: "no_opportunity" })).title, "Nothing to do right now");
  const cool = headline(status({ action: "wait_until", cause: "at_target", reason: "Indoor 66.0°F is already at or below your 68°F target." }));
  assert.deepEqual([cool.title, cool.tone, cool.urgent], ["Cool enough already", "quiet", false]);
  // A cause this version of the app has never heard of still gets a sensible headline.
  assert.equal(headline(status({ action: "wait_until", cause: "something_new" })).title, "Nothing to do right now");
  assert.equal(headline(status({ action: "wait_until", cause: "not_useful" }, { windows_state: { last_action: "open" } })).eyebrow, "Windows open");
});

test("a status with no decision at all doesn't throw", () => {
  assert.equal(headline({}).title, "Nothing to do right now");
  assert.deepEqual(reasoningChips({ outdoor: null }, prefs()), []);
});

const chip = (chips, start) => chips.find((c) => c.label.startsWith(start));

test("the temperature chip uses the engine's margin", () => {
  const cool = reasoningChips(status({ action: "open" }), prefs());
  assert.equal(chip(cool, "64° outside").state, "ok");
  // 74 outside vs 76 inside: cooler, but not by the 2.5° it takes to open.
  const close = status({ action: "close" });
  close.outdoor.temp_f = 74;
  assert.equal(chip(reasoningChips(close, prefs()), "74° outside").state, "bad");
  // With the windows already open, any margin at all keeps them open.
  close.windows_state.last_action = "open";
  assert.equal(chip(reasoningChips(close, prefs()), "74° outside").state, "ok");
});

test("when the advice is about a later hour, the chip quotes that hour", () => {
  const s = status({ action: "open", open_at: "2026-07-14T22:00:00-06:00" });
  s.outdoor.temp_f = 77;   // Right now it is warmer outside than in.
  const chips = reasoningChips(s, prefs());
  assert.equal(chips[0].label, "61° outside at 10:00 PM, 76° inside");
  assert.equal(chips[0].state, "ok");
});

test("gates that are off show their reading as plain information", () => {
  const chips = reasoningChips(status({ action: "open" }), prefs());
  assert.equal(chip(chips, "Dew point").state, "info");
  assert.equal(chip(chips, "AQI").state, "info");
  assert.equal(chip(chips, "Rain"), undefined);
  assert.equal(chip(chips, "Gusts"), undefined);
  assert.equal(chip(chips, "Wind 6 mph WNW").state, "info");
});

test("gates that are on pass or fail against their limit", () => {
  const on = prefs({
    gating: { max_dew_point_f: 50, max_aqi: 100 },
    warnings: { warn_on_rain: true, max_rain_chance_pct: 20, warn_on_gusts: true, max_gust_mph: 10, bad_wind_sector_deg: [270, 0] },
  });
  const chips = reasoningChips(status({ action: "close" }), on);
  assert.equal(chip(chips, "Dew point 51°").state, "bad");   // 51 > 50
  assert.equal(chip(chips, "AQI 28").state, "ok");
  assert.equal(chip(chips, "Rain 4%").state, "ok");
  assert.equal(chip(chips, "Gusts 11 mph").state, "bad");    // 11 > 10
  assert.equal(chip(chips, "Wind from WNW").state, "bad");   // 290° is inside 270–360
});

test("a calm night isn't shown as wind from the north", () => {
  const calm = status({ action: "open" });
  Object.assign(calm.outdoor, { wind_mph: 0, gust_mph: 0, wind_dir_deg: null });
  const on = prefs({ warnings: { warn_on_rain: false, warn_on_gusts: false, bad_wind_sector_deg: [270, 0] } });
  assert.equal(chip(reasoningChips(calm, on), "No wind").state, "ok");
  assert.equal(chip(reasoningChips(calm, prefs()), "Wind 0 mph").label, "Wind 0 mph");
});

test("a reading exactly at its limit passes, as in the engine", () => {
  const on = prefs({ gating: { max_dew_point_f: 51, max_aqi: 28 } });
  const chips = reasoningChips(status({ action: "open" }), on);
  assert.equal(chip(chips, "Dew point").state, "ok");
  assert.equal(chip(chips, "AQI").state, "ok");
});

test("too cold outside gets its own chip", () => {
  const s = status({ action: "close", cause: "too_cold" });
  s.outdoor.temp_f = 48;
  assert.equal(chip(reasoningChips(s, prefs()), "Too cold out").state, "bad");
  assert.equal(chip(reasoningChips(status({ action: "open" }), prefs()), "Too cold out"), undefined);
});

test("target chip", () => {
  assert.equal(chip(reasoningChips(status({ action: "open" }), prefs()), "8° above target").state, "info");
  const at = status({ action: "wait_until" });
  at.indoor.temperature_f = 68;
  assert.equal(chip(reasoningChips(at, prefs()), "At your 68° target").state, "ok");
});

test("wind sectors wrap past north", () => {
  assert.equal(inSector(350, [340, 20]), true);
  assert.equal(inSector(10, [340, 20]), true);
  assert.equal(inSector(180, [340, 20]), false);
  assert.equal(inSector(100, [90, 180]), true);
  assert.equal(inSector(200, [90, 180]), false);
  assert.equal(inSector(null, [90, 180]), false);
  assert.equal(inSector(100, null), false);
});

test("history words an unsent close on a shut house as 'keep closed'", () => {
  // Newest first, as the API returns them: one night, then the next afternoon.
  const events = [
    { action: "close", cause: "warmup", title: "Close the windows", notified: false, windows: [] },      // 2 pm, already shut
    { action: "wait_until", cause: "at_target", title: "Keep the windows closed", notified: false },
    { action: "close", cause: "comfort_floor", title: "Close the windows", notified: true, windows: [] }, // told to close
    { action: "open", cause: "cooling", title: "Open the windows at 23:00", notified: true },
    { action: "close", cause: "warmup", title: "Close the windows", notified: false, windows: [] },      // before anything was open
  ];
  assert.deepEqual(historyTitles(events), [
    "Keep the windows closed",
    "Keep the windows closed",
    "Close the windows",
    "Open the windows at 11:00 PM",
    "Keep the windows closed",
  ]);
});

test("history keeps 'close' for a silent close while the windows are open", () => {
  // A commuter morning: it warmed up before they left, and nothing was sent
  // because they shut the windows on the way out.
  const events = [
    { action: "close", cause: "warmup", title: "Close the windows", notified: false, windows: [] },
    { action: "open", cause: "cooling", title: "Open the windows", notified: true },
  ];
  assert.deepEqual(historyTitles(events), ["Close the windows", "Open the windows"]);
});

test("history: closing one window leaves the house open", () => {
  const events = [
    { action: "close", cause: "warmup", title: "Close the windows", notified: false, windows: [] },
    { action: "close", cause: "rain", title: "Close: Bedroom", notified: true, windows: ["bedroom"] },
    { action: "open", cause: "cooling", title: "Open the windows", notified: true },
  ];
  assert.deepEqual(historyTitles(events), ["Close the windows", "Close: Bedroom", "Open the windows"]);
  assert.deepEqual(historyTitles([]), []);
  assert.deepEqual(historyTitles([{ action: "open", notified: true }]), ["open"]);
});
