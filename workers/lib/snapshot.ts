/**
 * Everything between "what is stored for a user" and "one engine
 * decision": the hosted counterpart of `Runtime.snapshot()` in
 * `src/nightcool/runtime.py`. The API's status endpoint and the cron job
 * both go through here, so they can't disagree about what the house
 * should do.
 */
import {
  decide,
  indoorToUse,
  recentCloseCause,
  targetFor,
  trackIndoor,
  windowsOpenNow,
  type Decision,
  type HourlyForecast,
  type IndoorEstimate,
  type WindowState,
} from "../engine/engine";
import { isValidTimeZone, localTimeIn, parseIso, type LocalTime } from "../engine/time";
import { applyAqi, AqiUnavailable, getAqi, type AqiReading } from "./aqi";
import type { Ctx } from "./context";
import { DEFAULT_INDOOR_F } from "./env";
import type { StoredPreferences, UserState } from "./preferences";
import { cachedTimezone, getForecast, WeatherError, type WeatherHour } from "./weather";

/** Something that degraded a snapshot without stopping it. */
export interface Problem {
  source: "weather" | "air_quality";
  message: string;
}

/** One consistent look at the house: inputs, and the decision they give. */
export interface Snapshot {
  now: LocalTime;
  timezone: string | null;
  /** The reading as it was typed in. */
  indoor_f: number;
  /** Where it has probably got to since, for the next poll to carry on from. */
  indoor_estimate: IndoorEstimate;
  /** The number the decision was made with: one of the two above. */
  decision_indoor_f: number;
  target_f: number;
  indoor_source: string;
  indoor_updated_at: string | null;
  forecast: HourlyForecast[];
  aqi: AqiReading | null;
  decision: Decision;
  window_state: WindowState;
  problems: Problem[];
}

function parseStamp(value: string | null): LocalTime | null {
  if (!value) return null;
  try {
    return parseIso(value);
  } catch {
    return null;
  }
}

/** The engine's memory of what the user was last told, from `user_state`. */
export function windowStateFrom(state: UserState): WindowState {
  return {
    last_action: state.last_action,
    last_action_at: parseStamp(state.last_action_at),
    open_windows: [...state.open_windows],
    away_since: parseStamp(state.away_since),
    opens_at: parseStamp(state.opens_at),
    last_close_cause: state.last_close_cause,
    last_close_at: parseStamp(state.last_close_at),
  };
}

function savedEstimate(state: UserState): IndoorEstimate | null {
  const saved = state.indoor_estimate;
  const at = parseStamp(saved?.at ?? null);
  return saved === null || at === null ? null : { ...saved, at };
}

function knownZone(name: string | null | undefined): string | null {
  return typeof name === "string" && name !== "" && isValidTimeZone(name) ? name : null;
}

export interface SnapshotOptions {
  nowEpoch: number;
  /**
   * "gate": ask for air quality only if the user gates on it, which is
   * all a decision needs. "display": always ask, so the dashboard can
   * show it; the answer is cached per neighbourhood either way.
   */
  airQuality: "gate" | "display";
}

/**
 * Gather every input and run the engine once. The user must have a
 * location. The weather or air-quality service being unreachable does not
 * throw: the decision says there is no forecast, and `problems` says why.
 */
export async function takeSnapshot(
  ctx: Ctx,
  prefs: StoredPreferences,
  state: UserState,
  options: SnapshotOptions,
): Promise<Snapshot> {
  const location = prefs.location;
  if (location === null) throw new Error("takeSnapshot needs a location");
  const { nowEpoch } = options;
  const problems: Problem[] = [];

  let hours: WeatherHour[] = [];
  let zone = knownZone(location.timezone);
  try {
    const forecast = await getForecast(ctx, location.latitude, location.longitude, {
      nowEpoch,
      gusts: prefs.warnings.warn_on_gusts,
    });
    hours = forecast.hours;
    zone ??= knownZone(forecast.timezone);
  } catch (error) {
    if (!(error instanceof WeatherError)) throw error;
    problems.push({ source: "weather", message: error.message });
    zone ??= knownZone(await cachedTimezone(ctx, location.latitude, location.longitude));
  }

  const gated = prefs.gating.max_aqi !== null;
  let reading: AqiReading | null = null;
  if (hours.length > 0 && (gated || options.airQuality === "display")) {
    try {
      reading = await getAqi(ctx, location.latitude, location.longitude, {
        nowEpoch,
        preferred: prefs.gating.aqi_provider,
      });
    } catch (error) {
      if (!(error instanceof AqiUnavailable)) throw error;
      // Unknown air quality passes the gate (see HourlyForecast). It is
      // only worth mentioning to someone who asked for the gate.
      if (gated) problems.push({ source: "air_quality", message: error.message });
    }
  }

  // The engine writes clock times into its messages straight from these
  // timestamps, so they go on the house's clock. With no zone known at all
  // (only possible while the forecast is failing too) UTC stands in.
  const clock = zone ?? "UTC";
  const forecast: HourlyForecast[] = applyAqi(
    hours.map((hour) => ({
      timestamp: localTimeIn(hour.epoch, clock),
      temperature_f: hour.temperature_f,
      wind_speed_mph: hour.wind_speed_mph,
      wind_gust_mph: hour.wind_gust_mph,
      wind_direction_deg: hour.wind_direction_deg,
      rain_chance_pct: hour.rain_chance_pct,
      dew_point_f: hour.dew_point_f,
      aqi: null,
    })),
    reading,
  );

  const now = localTimeIn(nowEpoch, clock);
  const indoor = state.indoor_temp_f ?? DEFAULT_INDOOR_F;
  const windowState = windowStateFrom(state);
  // Nobody types a new reading every 15 minutes, so work out where the house
  // has got to since the last one.
  const estimate = trackIndoor(
    savedEstimate(state), indoor, state.indoor_temp_at, windowState, now,
    forecast[0]?.temperature_f ?? null,
  );
  const [decisionIndoor, isEstimate] = indoorToUse(estimate);
  const decision = decide(now, prefs.schedule, decisionIndoor, forecast, prefs.gating, {
    windows: prefs.windows,
    prefs: prefs.prefs,
    comfort_floor: prefs.comfort_floor,
    warnings: prefs.warnings,
    open_windows: windowsOpenNow(windowState, now),
    closed_for: recentCloseCause(windowState, now),
    indoor_is_estimate: isEstimate,
  });
  return {
    now,
    timezone: zone,
    indoor_f: indoor,
    indoor_estimate: estimate,
    decision_indoor_f: decisionIndoor,
    target_f: targetFor(now, prefs.schedule),
    // The name the self-hosted backend reports for a hand-entered reading.
    indoor_source: "ManualSource",
    indoor_updated_at: state.indoor_temp_at,
    forecast,
    aqi: reading,
    decision,
    window_state: windowState,
    problems,
  };
}
