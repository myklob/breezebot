/**
 * National Weather Service forecast, cached in KV — the hosted counterpart
 * of `src/nightcool/providers/weather.py`.
 *
 * NWS is free and needs no key, which the project treats as a hard
 * requirement. It takes two requests: `/points/{lat},{lon}` says which
 * forecast grid cell covers a place (and its time zone), then that cell's
 * hourly forecast is fetched. The hourly forecast has sustained wind but no
 * gusts; those come from the cell's raw grid data, fetched only for people
 * who turned the gust warning on.
 *
 * Caching, all in KV:
 *   pt:{lat},{lon}            the grid cell for a point; changes rarely
 *   wx:{geohash5}:{15 min}    the parsed forecast, shared by nearby houses
 *   gust:{geohash5}:{hour}    gust spans from the raw grid
 */
import { cacheGet, cachePut, type Ctx } from "./context";
import { DEFAULT_NWS_USER_AGENT } from "./env";
import { geohashEncode } from "./geohash";
import { BudgetExceeded, describeFetchError } from "./http";

export const NWS_BASE = "https://api.weather.gov";
// How much forecast to keep: enough to plan tonight and draw tomorrow.
export const FORECAST_HOURS = 24;
const MAX_ATTEMPTS = 2; // One try plus one retry.
// NWS only resolves points to 4 decimal places; more than that earns a 301.
const COORD_DECIMALS = 4;
const KMH_TO_MPH = 0.621371;
const MS_TO_MPH = 2.236936;

export const WEATHER_BUCKET_S = 15 * 60;
const GUST_BUCKET_S = 60 * 60;
// Entries outlive their bucket so the previous one can stand in when NWS
// has one of its bad moments.
const WEATHER_TTL_S = 2 * WEATHER_BUCKET_S;
const GUST_TTL_S = 2 * GUST_BUCKET_S;
const POINT_TTL_S = 7 * 24 * 60 * 60;

const WIND_DIRECTIONS_DEG: Record<string, number> = {
  N: 0.0, NNE: 22.5, NE: 45.0, ENE: 67.5,
  E: 90.0, ESE: 112.5, SE: 135.0, SSE: 157.5,
  S: 180.0, SSW: 202.5, SW: 225.0, WSW: 247.5,
  W: 270.0, WNW: 292.5, NW: 315.0, NNW: 337.5,
};

/** The forecast could not be fetched or understood. `message` is safe to show. */
export class WeatherError extends Error {
  constructor(
    message: string,
    /** The HTTP status, when the weather service answered with an error. */
    readonly status?: number,
  ) {
    super(message);
  }
}

/** The grid cell NWS assigns to a point. */
export interface NwsMetadata {
  forecast_hourly: string;
  grid_data: string | null;
  timezone: string | null;
}

/** One forecast hour as cached: the engine's fields, with the time as plain
 * epoch seconds so each house can put it on its own clock. */
export interface WeatherHour {
  epoch: number;
  temperature_f: number;
  wind_speed_mph: number;
  wind_gust_mph: number;
  wind_direction_deg: number | null;
  rain_chance_pct: number;
  dew_point_f: number | null;
}

/** [start epoch, end epoch, gust mph] */
export type GustSpan = [number, number, number];

interface CachedForecast {
  hours: WeatherHour[];
  timezone: string | null;
  grid_data: string | null;
}

export interface Forecast {
  hours: WeatherHour[];
  /** The forecast area's IANA zone, when NWS said. */
  timezone: string | null;
}

// ---- parsing (same rules as the Python provider) -----------------------------------

/** "10 mph" or "5 to 10 mph" → mph; the upper bound of a range. */
export function parseWindSpeedMph(text: unknown): number {
  if (typeof text !== "string" || text === "") return 0.0;
  const numbers = text.match(/\d+(?:\.\d+)?/g);
  if (!numbers) return 0.0;
  return Number(numbers[numbers.length - 1]);
}

/** "NNW" → degrees. Null if there isn't one: NWS leaves it blank on calm
 * hours, and 0 would mean north. */
export function parseWindDirectionDeg(text: unknown): number | null {
  if (typeof text !== "string") return null;
  return WIND_DIRECTIONS_DEG[text.trim().toUpperCase()] ?? null;
}

/**
 * Round to the precision NWS accepts and drop trailing zeros:
 * `39.7400000001` and `39.7400` both redirect; `39.74` does not.
 */
export function formatCoordinate(value: number): string {
  let text = value.toFixed(COORD_DECIMALS);
  if (text.includes(".")) text = text.replace(/0+$/, "").replace(/\.$/, "");
  return text === "" || text === "-0" ? "0" : text;
}

const DURATION_RE = /^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?$/;

/** Parse a grid `validTime` such as `2024-06-15T22:00:00+00:00/PT3H` into
 * [start, end] epoch seconds. Null for anything unexpected. */
export function parseValidTime(validTime: string): [number, number] | null {
  const slash = validTime.indexOf("/");
  if (slash < 0) return null;
  const match = DURATION_RE.exec(validTime.slice(slash + 1));
  const startMs = Date.parse(validTime.slice(0, slash));
  if (match === null || Number.isNaN(startMs)) return null;
  const span =
    Number(match[1] ?? 0) * 86400 + Number(match[2] ?? 0) * 3600 + Number(match[3] ?? 0) * 60;
  const start = Math.floor(startMs / 1000);
  return [start, start + span];
}

/** Gust spans from an NWS raw gridpoint payload (or just its windGust layer). */
export function parseGridGusts(grid: unknown): GustSpan[] {
  const layer = ((grid as any)?.properties?.windGust ?? {}) as { uom?: string; values?: unknown[] };
  const uom = String(layer.uom ?? "").toLowerCase();
  const factor = uom.includes("km_h") ? KMH_TO_MPH : uom.includes("m_s") ? MS_TO_MPH : 1.0;
  const spans: GustSpan[] = [];
  for (const item of Array.isArray(layer.values) ? layer.values : []) {
    const value = (item as any)?.value;
    const span = parseValidTime(String((item as any)?.validTime ?? ""));
    if (typeof value !== "number" || span === null) continue;
    spans.push([span[0], span[1], value * factor]);
  }
  return spans;
}

/**
 * Pull the `windGust` layer out of the raw grid response without parsing
 * the rest. The whole document is a megabyte or more of layers we don't
 * use, and parsing all of it would spend most of a free-plan invocation's
 * CPU allowance. Returns null if the layer can't be found this way.
 */
export function extractWindGustLayer(text: string): unknown {
  const key = text.indexOf('"windGust"');
  if (key < 0) return null;
  const open = text.indexOf("{", key);
  if (open < 0) return null;
  let depth = 0;
  let inString = false;
  for (let i = open; i < text.length; i++) {
    const char = text.charCodeAt(i);
    if (inString) {
      if (char === 92) i += 1; // Backslash: skip the escaped character.
      else if (char === 34) inString = false;
    } else if (char === 34) {
      inString = true;
    } else if (char === 123) {
      depth += 1;
    } else if (char === 125) {
      depth -= 1;
      if (depth === 0) {
        try {
          return JSON.parse(text.slice(open, i + 1));
        } catch {
          return null;
        }
      }
    }
  }
  return null;
}

/** NWS reports dew point in °C by convention even in a °F forecast. */
function parseDewpointF(dewpoint: unknown): number | null {
  const value = (dewpoint as any)?.value;
  if (typeof value !== "number") return null;
  const unit = String((dewpoint as any)?.unitCode ?? "").toLowerCase();
  return unit.includes("degc") || unit === "" ? (value * 9.0) / 5.0 + 32.0 : value;
}

export function parsePeriod(period: any): WeatherHour {
  const startMs = Date.parse(period.startTime);
  let temperature = Number(period.temperature);
  if (Number.isNaN(startMs) || period.temperature === null || !Number.isFinite(temperature)) {
    throw new TypeError("forecast period is missing its time or temperature");
  }
  if (period.temperatureUnit === "C") temperature = (temperature * 9.0) / 5.0 + 32.0;
  const rain = period.probabilityOfPrecipitation?.value;
  const wind = parseWindSpeedMph(period.windSpeed);
  return {
    epoch: Math.floor(startMs / 1000),
    temperature_f: temperature,
    wind_speed_mph: wind,
    // Until real gusts are merged in, sustained wind stands in for them.
    wind_gust_mph: period.windGust ? parseWindSpeedMph(period.windGust) : wind,
    wind_direction_deg: parseWindDirectionDeg(period.windDirection),
    rain_chance_pct: typeof rain === "number" ? rain : 0.0,
    dew_point_f: parseDewpointF(period.dewpoint),
  };
}

/** The first `hours` periods that haven't ended yet. NWS sometimes serves a
 * forecast whose first periods are already in the past. */
export function parseForecast(data: any, nowEpoch: number, hours: number): WeatherHour[] {
  try {
    const periods: any[] = data.properties.periods;
    const current = periods.filter((p) => {
      if (!p.endTime) return true;
      const endMs = Date.parse(p.endTime);
      if (Number.isNaN(endMs)) throw new TypeError("forecast period has an unreadable end time");
      return endMs / 1000 > nowEpoch;
    });
    return current.slice(0, hours).map(parsePeriod);
  } catch {
    throw new WeatherError("The National Weather Service sent a forecast in an unexpected format.");
  }
}

/** Fill in real gust speeds. A gust is never less than the sustained wind. */
export function withGusts(hours: WeatherHour[], spans: GustSpan[]): WeatherHour[] {
  return hours.map((hour) => {
    const span = spans.find(([start, end]) => start <= hour.epoch && hour.epoch < end);
    return span ? { ...hour, wind_gust_mph: Math.max(span[2], hour.wind_speed_mph) } : hour;
  });
}

// ---- fetching -------------------------------------------------------------------------

function userAgent(ctx: Ctx): string {
  // NWS asks API clients to identify themselves.
  return (ctx.env.NWS_USER_AGENT ?? "").trim() || DEFAULT_NWS_USER_AGENT;
}

/**
 * GET from api.weather.gov with one retry on a 5xx or a network error.
 * Error messages leave the URL out: it pins down where a user lives, and
 * these messages end up in logs.
 */
async function nwsGet(ctx: Ctx, url: string, what: "point" | "forecast" | "grid"): Promise<Response> {
  // The forecast URLs come out of an NWS response; only follow them home.
  if (!url.startsWith(`${NWS_BASE}/`)) {
    throw new WeatherError("The National Weather Service sent an unexpected forecast address.");
  }
  let problem = "The National Weather Service could not be reached.";
  for (let attempt = 0; attempt < MAX_ATTEMPTS; attempt++) {
    let response: Response;
    try {
      response = await ctx.fetch(url, {
        headers: { "User-Agent": userAgent(ctx), Accept: "application/geo+json" },
        redirect: "follow",
      });
    } catch (error) {
      // Not a weather failure: the caller stops the run instead of
      // recording "no forecast" for someone whose forecast was never asked for.
      if (error instanceof BudgetExceeded) throw error;
      problem = `The National Weather Service could not be reached (${describeFetchError(error)}).`;
      continue;
    }
    if (response.status >= 500) {
      problem = `The National Weather Service returned HTTP ${response.status}.`;
      continue;
    }
    if (response.status === 404 && what === "point") {
      throw new WeatherError(
        "The National Weather Service has no forecast for this location " +
          "(it only covers the United States).",
      );
    }
    if (response.status >= 400) {
      throw new WeatherError(`The National Weather Service returned HTTP ${response.status}.`, response.status);
    }
    return response;
  }
  throw new WeatherError(problem);
}

async function nwsJson(ctx: Ctx, url: string, what: "point" | "forecast"): Promise<any> {
  const response = await nwsGet(ctx, url, what);
  try {
    return await response.json();
  } catch {
    throw new WeatherError("The National Weather Service returned something that isn't JSON.");
  }
}

/** Which forecast grid cell covers a point, and its time zone. */
export async function resolvePoint(ctx: Ctx, latitude: number, longitude: number): Promise<NwsMetadata> {
  const point = `${formatCoordinate(latitude)},${formatCoordinate(longitude)}`;
  const key = `pt:${point}`;
  const cached = await cacheGet<NwsMetadata>(ctx, key);
  if (cached && typeof cached.forecast_hourly === "string") return cached;
  return askForPoint(ctx, latitude, longitude);
}

/** Ask the weather service about a point, whatever the cache says, and remember the answer. */
async function askForPoint(ctx: Ctx, latitude: number, longitude: number): Promise<NwsMetadata> {
  const point = `${formatCoordinate(latitude)},${formatCoordinate(longitude)}`;
  const data = await nwsJson(ctx, `${NWS_BASE}/points/${point}`, "point");
  const props = data?.properties ?? {};
  if (typeof props.forecastHourly !== "string" || props.forecastHourly === "") {
    throw new WeatherError("The National Weather Service has no hourly forecast for this location.");
  }
  const metadata: NwsMetadata = {
    forecast_hourly: props.forecastHourly,
    grid_data: typeof props.forecastGridData === "string" ? props.forecastGridData : null,
    timezone: typeof props.timeZone === "string" ? props.timeZone : null,
  };
  await cachePut(ctx, `pt:${point}`, metadata, POINT_TTL_S);
  return metadata;
}

/** Drop what is remembered about a point. Its key says where someone lives. */
export async function forgetPoint(ctx: Ctx, latitude: number, longitude: number): Promise<void> {
  try {
    await ctx.env.CACHE.delete(`pt:${formatCoordinate(latitude)},${formatCoordinate(longitude)}`);
  } catch (error) {
    console.warn(`cache delete failed: ${error instanceof Error ? error.name : "error"}`);
  }
}

/**
 * The hourly forecast for a point as NWS sends it, and the grid cell it
 * came from. NWS redraws its grid now and then, and the old cell's address
 * stops working while the cache still holds it, so a "not found" is worth
 * one more question about the point.
 */
async function hourlyForecast(
  ctx: Ctx,
  latitude: number,
  longitude: number,
): Promise<{ metadata: NwsMetadata; data: any }> {
  const metadata = await resolvePoint(ctx, latitude, longitude);
  try {
    return { metadata, data: await nwsJson(ctx, metadata.forecast_hourly, "forecast") };
  } catch (error) {
    if (!(error instanceof WeatherError) || error.status !== 404) throw error;
    const fresh = await askForPoint(ctx, latitude, longitude);
    if (fresh.forecast_hourly === metadata.forecast_hourly) throw error;
    return { metadata: fresh, data: await nwsJson(ctx, fresh.forecast_hourly, "forecast") };
  }
}

async function loadGusts(ctx: Ctx, cell: string, gridUrl: string, nowEpoch: number): Promise<GustSpan[]> {
  const key = `gust:${cell}:${Math.floor(nowEpoch / GUST_BUCKET_S)}`;
  const cached = await cacheGet<GustSpan[]>(ctx, key);
  if (Array.isArray(cached)) return cached;
  const response = await nwsGet(ctx, gridUrl, "grid");
  const text = await response.text();
  const layer = extractWindGustLayer(text);
  const all = parseGridGusts(layer !== null ? { properties: { windGust: layer } } : JSON.parse(text));
  // Keep only what the forecast window can use.
  const horizon = nowEpoch + (FORECAST_HOURS + 2) * 3600;
  const spans = all.filter(([start, end]) => end > nowEpoch - 3600 && start < horizon);
  await cachePut(ctx, key, spans, GUST_TTL_S);
  return spans;
}

/**
 * The hourly forecast for a house, current hour first.
 *
 * Throws WeatherError when there is nothing to work with. If NWS fails but
 * the previous quarter-hour's forecast is still cached, that is used
 * instead: fifteen minutes stale beats telling someone there's no forecast.
 */
export async function getForecast(
  ctx: Ctx,
  latitude: number,
  longitude: number,
  options: { nowEpoch: number; gusts?: boolean; hours?: number },
): Promise<Forecast> {
  const { nowEpoch } = options;
  const hours = options.hours ?? FORECAST_HOURS;
  const cell = geohashEncode(latitude, longitude);
  const bucket = Math.floor(nowEpoch / WEATHER_BUCKET_S);

  let entry = await cacheGet<CachedForecast>(ctx, `wx:${cell}:${bucket}`);
  if (!entry || !Array.isArray(entry.hours)) {
    try {
      const { metadata, data } = await hourlyForecast(ctx, latitude, longitude);
      entry = {
        hours: parseForecast(data, nowEpoch, hours),
        timezone: metadata.timezone,
        grid_data: metadata.grid_data,
      };
      await cachePut(ctx, `wx:${cell}:${bucket}`, entry, WEATHER_TTL_S);
    } catch (error) {
      if (!(error instanceof WeatherError)) throw error;
      const previous = await cacheGet<CachedForecast>(ctx, `wx:${cell}:${bucket - 1}`);
      if (!previous || !Array.isArray(previous.hours)) throw error;
      entry = previous;
    }
  }

  let result = entry.hours;
  if (options.gusts && result.length > 0 && entry.grid_data) {
    try {
      result = withGusts(result, await loadGusts(ctx, cell, entry.grid_data, nowEpoch));
    } catch (error) {
      if (error instanceof BudgetExceeded) throw error;
      // Gusts are a refinement: without the grid, sustained wind stands in.
    }
  }
  // Drop hours that have ended since the entry was cached.
  result = result.filter((hour) => hour.epoch + 3600 > nowEpoch).slice(0, hours);
  return { hours: result, timezone: entry.timezone };
}

/** The time zone remembered for a point, without asking NWS. For when the
 * forecast itself just failed and another request would fail the same way. */
export async function cachedTimezone(ctx: Ctx, latitude: number, longitude: number): Promise<string | null> {
  const point = `${formatCoordinate(latitude)},${formatCoordinate(longitude)}`;
  return (await cacheGet<NwsMetadata>(ctx, `pt:${point}`))?.timezone ?? null;
}

/** The NWS time zone for a point, or a WeatherError saying why not. */
export async function lookupTimezone(ctx: Ctx, latitude: number, longitude: number): Promise<string | null> {
  return (await resolvePoint(ctx, latitude, longitude)).timezone;
}
