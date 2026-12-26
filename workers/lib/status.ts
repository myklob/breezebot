/**
 * The body of `GET /api/status`: the current decision and everything
 * behind it, in the shape `get_status` in `src/nightcool/web/app.py`
 * returns.
 */
import {
  formatNotification,
  projectTimeline,
  recentCloseCause,
  windowsOpenNow,
  type Decision,
  type HourlyForecast,
} from "../engine/engine";
import { fmt1 } from "../engine/format";
import { WEEKDAY_KEYS, type Window } from "../engine/models";
import { toIso, weekday } from "../engine/time";
import { aqiCategory } from "./aqi";
import type { Ctx } from "./context";
import { VERSION } from "./env";
import type { JsonObject } from "./http";
import type { StoredPreferences, UserState } from "./preferences";
import { takeSnapshot } from "./snapshot";

function hourJson(hour: HourlyForecast): JsonObject {
  return {
    ts: toIso(hour.timestamp),
    temp_f: hour.temperature_f,
    dew_point_f: hour.dew_point_f,
    wind_mph: hour.wind_speed_mph,
    gust_mph: hour.wind_gust_mph,
    wind_dir_deg: hour.wind_direction_deg,
    rain_pct: hour.rain_chance_pct,
    aqi: hour.aqi,
  };
}

export function decisionJson(decision: Decision, windows: readonly Window[]): JsonObject {
  const [title, body] = formatNotification(decision, windows);
  const names = new Map(windows.map((w) => [w.id, w.name]));
  return {
    action: decision.action,
    cause: decision.cause,
    title,
    reason: decision.reason,
    body,
    windows: decision.eligible_windows.map((id) => ({ id, name: names.get(id) ?? id })),
    open_at: decision.open_at === null ? null : toIso(decision.open_at),
    close_at: decision.close_at === null ? null : toIso(decision.close_at),
    warnings: [...decision.warnings],
    expected_indoor_f: decision.expected_indoor_f,
  };
}

export async function statusJson(
  ctx: Ctx,
  prefs: StoredPreferences,
  state: UserState,
  nowEpoch: number,
): Promise<JsonObject> {
  const location = prefs.location;
  if (location === null) return { needs_onboarding: true, version: VERSION };

  const snap = await takeSnapshot(ctx, prefs, state, { nowEpoch, airQuality: "display" });
  const day = WEEKDAY_KEYS[weekday(snap.now)] ?? "mon";
  const today = prefs.schedule[day];
  const current = snap.forecast[0] ?? null;
  const ws = snap.window_state;
  const timeline = projectTimeline(prefs.schedule, snap.decision_indoor_f, snap.forecast, prefs.gating, {
    windows: prefs.windows,
    prefs: prefs.prefs,
    comfort_floor: prefs.comfort_floor,
    warnings: prefs.warnings,
    windows_open_now: windowsOpenNow(ws, snap.now).length > 0,
    closed_for: recentCloseCause(ws, snap.now),
  });
  return {
    needs_onboarding: false,
    version: VERSION,
    now: toIso(snap.now),
    timezone: snap.timezone,
    indoor: {
      temperature_f: snap.indoor_f,
      estimate_f: Number(fmt1(snap.indoor_estimate.temperature_f)),
      source: snap.indoor_source,
      updated_at: snap.indoor_updated_at,
    },
    outdoor:
      current === null
        ? null
        : {
            ...hourJson(current),
            aqi_source: snap.aqi?.source ?? null,
            aqi_category: current.aqi === null ? null : aqiCategory(current.aqi),
          },
    today: {
      weekday: day,
      target_f: today.target_f,
      leave_at: today.leave_at,
      home_all_day: today.home_all_day,
    },
    target_f: snap.target_f,
    decision: decisionJson(snap.decision, prefs.windows),
    windows_state: {
      last_action: ws.last_action,
      since: ws.last_action_at === null ? null : toIso(ws.last_action_at),
      opens_at: ws.opens_at === null ? null : toIso(ws.opens_at),
      open_windows: [...ws.open_windows],
    },
    timeline: timeline.map((point) => ({
      ts: toIso(point.timestamp),
      outdoor_f: point.outdoor_f,
      indoor_f: Number(fmt1(point.indoor_f)),
      windows_open: point.windows_open,
    })),
    forecast: snap.forecast.map(hourJson),
    problems: snap.problems.map((problem) => ({ source: problem.source, message: problem.message })),
    location: {
      address: location.address,
      latitude: location.latitude,
      longitude: location.longitude,
    },
  };
}
