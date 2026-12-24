/**
 * Air quality — the hosted counterpart of `src/nightcool/providers/aqi.py`.
 *
 * Three sources, tried in order until one answers:
 *   AirNow      the EPA's monitors            (deployment secret AIRNOW_API_KEY)
 *   PurpleAir   community sensors, corrected  (deployment secret PURPLEAIR_API_KEY)
 *   Open-Meteo  modeled US AQI, with a forecast (no key)
 *
 * Readings are cached in KV for half an hour per ~5 km cell. The services
 * are asked about the centre of that cell, not the house: it's the same
 * air, and it keeps home coordinates out of third-party logs.
 */
import { cacheGet, cachePut, type Ctx } from "./context";
import { geohashCenter, geohashEncode } from "./geohash";
import { BudgetExceeded, describeFetchError } from "./http";

const AIRNOW_URL = "https://www.airnowapi.org/aq/observation/latLong/current/";
const PURPLEAIR_URL = "https://api.purpleair.com/v1/sensors";
const OPEN_METEO_URL = "https://air-quality-api.open-meteo.com/v1/air-quality";

export const AQI_BUCKET_S = 30 * 60;
// A source that just failed isn't asked again for this long, so a dead API
// can't add a timeout to every page load.
const AQI_ERROR_TTL_S = 5 * 60;

const AIRNOW_DISTANCE_MILES = 25;
const PURPLEAIR_RADIUS_DEG = 0.06;
const PURPLEAIR_MAX_AGE_S = 3600;
// Above this raw cf_1 reading (µg/m³) the EPA switches to a quadratic correction.
const PURPLEAIR_HIGH_CONCENTRATION = 343.0;

// US EPA PM2.5 (µg/m³, 24-hour) → AQI breakpoints, as revised May 2024:
// [concentration low, concentration high, AQI low, AQI high].
const PM25_BREAKPOINTS: readonly [number, number, number, number][] = [
  [0.0, 9.0, 0, 50],
  [9.1, 35.4, 51, 100],
  [35.5, 55.4, 101, 150],
  [55.5, 125.4, 151, 200],
  [125.5, 225.4, 201, 300],
  [225.5, 325.4, 301, 500],
];

const AQI_CATEGORIES: readonly [number, string][] = [
  [50, "good"],
  [100, "moderate"],
  [150, "unhealthy for sensitive groups"],
  [200, "unhealthy"],
  [300, "very unhealthy"],
];

export type AqiSource = "airnow" | "purpleair" | "open_meteo";
export const AQI_PROVIDER_KINDS = ["auto", "airnow", "purpleair", "open_meteo"] as const;
export type AqiProviderKind = (typeof AQI_PROVIDER_KINDS)[number];

/** No air-quality reading could be obtained. `message` is safe to show. */
export class AqiUnavailable extends Error {}

export interface AqiReading {
  aqi: number;
  source: AqiSource;
  pollutant: string | null;
  /** [UTC hour as epoch seconds, AQI] for the hours ahead, when the source forecasts. */
  hourly: [number, number][];
}

/** The EPA's name for an AQI value. */
export function aqiCategory(aqi: number): string {
  for (const [ceiling, name] of AQI_CATEGORIES) {
    if (aqi <= ceiling) return name;
  }
  return "hazardous";
}

/** Round half to even, as Python's `round()` does, so both backends agree. */
function roundHalfEven(x: number): number {
  const floor = Math.floor(x);
  const diff = x - floor;
  if (diff < 0.5) return floor;
  if (diff > 0.5) return floor + 1;
  return floor % 2 === 0 ? floor : floor + 1;
}

/** PM2.5 concentration (µg/m³) → US AQI: truncate to one decimal, then
 * interpolate within the breakpoint band. */
export function pm25ToAqi(pm25: number): number {
  const c = Math.max(0.0, Math.floor(pm25 * 10 + 1e-9) / 10);
  for (const [cLo, cHi, aqiLo, aqiHi] of PM25_BREAKPOINTS) {
    if (c <= cHi) return roundHalfEven(((aqiHi - aqiLo) / (cHi - cLo)) * (c - cLo) + aqiLo);
  }
  return 500.0;
}

/**
 * The US EPA correction for a raw PurpleAir reading (cf_1 channel), with its
 * high-concentration extension:
 *
 *     PA <= 343 µg/m³:  PM2.5 = 0.52·PA − 0.086·RH + 5.75
 *     PA  > 343 µg/m³:  PM2.5 = 0.46·PA + 3.93e-4·PA² + 2.97
 */
export function epaCorrectPurpleAir(pm25Cf1: number, humidityPct: number): number {
  const pa = Math.max(pm25Cf1, 0.0);
  const corrected =
    pa <= PURPLEAIR_HIGH_CONCENTRATION
      ? 0.52 * pa - 0.086 * humidityPct + 5.75
      : 0.46 * pa + 3.93e-4 * pa ** 2 + 2.97;
  return Math.max(corrected, 0.0);
}

function median(values: number[]): number {
  const sorted = [...values].sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 === 1
    ? (sorted[mid] as number)
    : ((sorted[mid - 1] as number) + (sorted[mid] as number)) / 2;
}

/**
 * GET and decode JSON. Errors never include the URL or its parameters:
 * those carry API keys and a location, and these messages reach logs and
 * the app.
 */
async function getJson(
  ctx: Ctx,
  url: string,
  params: Record<string, string>,
  headers: Record<string, string>,
  service: string,
): Promise<any> {
  let response: Response;
  try {
    response = await ctx.fetch(`${url}?${new URLSearchParams(params)}`, { headers, redirect: "follow" });
  } catch (error) {
    // Out of budget is the run's problem, not this service's; see weather.ts.
    if (error instanceof BudgetExceeded) throw error;
    throw new AqiUnavailable(`${service} request failed (${describeFetchError(error)})`);
  }
  if (response.status === 401 || response.status === 403) {
    throw new AqiUnavailable(`${service} rejected the API key (HTTP ${response.status})`);
  }
  if (response.status >= 400) throw new AqiUnavailable(`${service} returned HTTP ${response.status}`);
  try {
    return await response.json();
  } catch {
    throw new AqiUnavailable(`${service} returned something that isn't JSON`);
  }
}

/** AirNow reports one AQI per pollutant for the nearest reporting area; the
 * headline number is the worst of them. */
async function airNow(ctx: Ctx, key: string, lat: number, lon: number): Promise<AqiReading> {
  const data = await getJson(
    ctx,
    AIRNOW_URL,
    {
      format: "application/json",
      latitude: lat.toFixed(4),
      longitude: lon.toFixed(4),
      distance: String(AIRNOW_DISTANCE_MILES),
      API_KEY: key,
    },
    {},
    "AirNow",
  );
  const rows = (Array.isArray(data) ? data : []).filter(
    (row) => row !== null && typeof row === "object" && typeof row.AQI === "number" && row.AQI >= 0,
  );
  if (rows.length === 0) {
    throw new AqiUnavailable(`AirNow has no monitor within ${AIRNOW_DISTANCE_MILES} miles`);
  }
  const worst = rows.reduce((a, b) => (b.AQI > a.AQI ? b : a));
  return {
    aqi: worst.AQI,
    source: "airnow",
    pollutant: typeof worst.ParameterName === "string" ? worst.ParameterName : null,
    hourly: [],
  };
}

/** The median of the outdoor PurpleAir sensors heard from in the last hour
 * within a few miles, each corrected with the EPA formula. One sensor is
 * noisy, and sometimes sits next to a barbecue. */
async function purpleAir(ctx: Ctx, key: string, lat: number, lon: number): Promise<AqiReading> {
  const lonRadius = PURPLEAIR_RADIUS_DEG / Math.max(Math.cos((lat * Math.PI) / 180), 0.1);
  const data = await getJson(
    ctx,
    PURPLEAIR_URL,
    {
      fields: "pm2.5_cf_1,humidity",
      location_type: "0", // Outdoor sensors only.
      max_age: String(PURPLEAIR_MAX_AGE_S),
      nwlat: (lat + PURPLEAIR_RADIUS_DEG).toFixed(4),
      nwlng: (lon - lonRadius).toFixed(4),
      selat: (lat - PURPLEAIR_RADIUS_DEG).toFixed(4),
      selng: (lon + lonRadius).toFixed(4),
    },
    { "X-API-Key": key },
    "PurpleAir",
  );
  const fields: unknown = data?.fields;
  const rows: unknown = data?.data;
  const pmIndex = Array.isArray(fields) ? fields.indexOf("pm2.5_cf_1") : -1;
  const rhIndex = Array.isArray(fields) ? fields.indexOf("humidity") : -1;
  if (pmIndex < 0 || rhIndex < 0 || !Array.isArray(rows)) {
    throw new AqiUnavailable("PurpleAir returned an unexpected format");
  }
  const corrected: number[] = [];
  for (const row of rows) {
    if (!Array.isArray(row) || typeof row[pmIndex] !== "number") continue;
    const humidity = typeof row[rhIndex] === "number" ? row[rhIndex] : 50.0;
    corrected.push(epaCorrectPurpleAir(row[pmIndex], humidity));
  }
  if (corrected.length === 0) throw new AqiUnavailable("No PurpleAir sensors reporting nearby");
  return { aqi: pm25ToAqi(median(corrected)), source: "purpleair", pollutant: "PM2.5", hourly: [] };
}

/** Modeled US AQI from open-meteo.com. An atmospheric model rather than a
 * monitor on the block, so it's the last resort — but it needs no account.
 * Data: Open-Meteo / CAMS, CC BY 4.0. */
async function openMeteo(ctx: Ctx, lat: number, lon: number): Promise<AqiReading> {
  const data = await getJson(
    ctx,
    OPEN_METEO_URL,
    {
      latitude: lat.toFixed(4),
      longitude: lon.toFixed(4),
      current: "us_aqi",
      hourly: "us_aqi",
      forecast_days: "2",
      timezone: "UTC",
    },
    {},
    "Open-Meteo",
  );
  const value: unknown = data?.current?.us_aqi;
  if (value === undefined) throw new AqiUnavailable("Open-Meteo returned an unexpected format");
  if (typeof value !== "number") throw new AqiUnavailable("Open-Meteo has no AQI for this location");
  const hourly: [number, number][] = [];
  const times: unknown[] = Array.isArray(data.hourly?.time) ? data.hourly.time : [];
  const values: unknown[] = Array.isArray(data.hourly?.us_aqi) ? data.hourly.us_aqi : [];
  for (let i = 0; i < Math.min(times.length, values.length); i++) {
    const hourValue = values[i];
    if (typeof hourValue !== "number" || typeof times[i] !== "string") continue;
    // Open-Meteo sends "2026-07-15T03:00" with no offset; we asked for UTC.
    const ms = Date.parse(`${times[i]}Z`);
    if (!Number.isNaN(ms)) hourly.push([Math.floor(ms / 1000), hourValue]);
  }
  return { aqi: value, source: "open_meteo", pollutant: null, hourly };
}

/** The sources to try, in order. A preferred source goes first; ones this
 * deployment has no key for are left out. */
export function providerOrder(ctx: Ctx, preferred: AqiProviderKind): AqiSource[] {
  const order: AqiSource[] = ["airnow", "purpleair", "open_meteo"];
  if (preferred !== "auto") {
    order.splice(order.indexOf(preferred), 1);
    order.unshift(preferred);
  }
  const usable: Record<AqiSource, boolean> = {
    airnow: Boolean(ctx.env.AIRNOW_API_KEY),
    purpleair: Boolean(ctx.env.PURPLEAIR_API_KEY),
    open_meteo: true,
  };
  return order.filter((source) => usable[source]);
}

async function fetchReading(ctx: Ctx, order: AqiSource[], lat: number, lon: number): Promise<AqiReading> {
  const problems: string[] = [];
  for (const source of order) {
    try {
      if (source === "airnow") return await airNow(ctx, ctx.env.AIRNOW_API_KEY as string, lat, lon);
      if (source === "purpleair") return await purpleAir(ctx, ctx.env.PURPLEAIR_API_KEY as string, lat, lon);
      return await openMeteo(ctx, lat, lon);
    } catch (error) {
      if (!(error instanceof AqiUnavailable)) throw error;
      problems.push(error.message);
    }
  }
  throw new AqiUnavailable(problems.join("; ") || "no AQI provider is configured");
}

interface CachedAqi {
  reading?: AqiReading;
  error?: string;
}

/** The current air quality near a house. Throws AqiUnavailable. */
export async function getAqi(
  ctx: Ctx,
  latitude: number,
  longitude: number,
  options: { nowEpoch: number; preferred?: AqiProviderKind },
): Promise<AqiReading> {
  const order = providerOrder(ctx, options.preferred ?? "auto");
  const cell = geohashEncode(latitude, longitude);
  // The first source is part of the key: two people in one cell who prefer
  // different sources must not be served each other's reading.
  const key = `aqi:${order[0]}:${cell}:${Math.floor(options.nowEpoch / AQI_BUCKET_S)}`;
  const cached = await cacheGet<CachedAqi>(ctx, key);
  if (cached?.reading && typeof cached.reading.aqi === "number") return cached.reading;
  if (typeof cached?.error === "string") throw new AqiUnavailable(cached.error);

  const centre = geohashCenter(cell);
  try {
    const reading = await fetchReading(ctx, order, centre.latitude, centre.longitude);
    await cachePut(ctx, key, { reading } satisfies CachedAqi, AQI_BUCKET_S);
    return reading;
  } catch (error) {
    if (!(error instanceof AqiUnavailable)) throw error;
    await cachePut(ctx, key, { error: error.message } satisfies CachedAqi, AQI_ERROR_TTL_S);
    throw error;
  }
}

/**
 * Stamp an AQI onto each forecast hour. The current hour gets the observed
 * value. Later hours get the source's own forecast when it has one, and
 * otherwise assume the current air persists — smoke rarely clears on the hour.
 */
export function applyAqi<T extends { timestamp: { epoch: number }; aqi: number | null }>(
  forecast: readonly T[],
  reading: AqiReading | null,
): T[] {
  if (reading === null) return [...forecast];
  const byHour = new Map(reading.hourly);
  return forecast.map((hour, i) => {
    let value = reading.aqi;
    if (i > 0 && byHour.size > 0) {
      const hourStart = Math.floor(hour.timestamp.epoch / 3600) * 3600;
      value = byHour.get(hourStart) ?? reading.aqi;
    }
    return { ...hour, aqi: value };
  });
}
