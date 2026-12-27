/**
 * The pieces under the endpoints: weather and air-quality fetching and
 * caching, and the small helpers that guard outbound requests.
 */
import { env } from "cloudflare:workers";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { aqiCategory, AqiUnavailable, getAqi, pm25ToAqi } from "../lib/aqi";
import { makeCtx } from "../lib/context";
import { timingSafeEqual } from "../lib/crypto";
import { geohashCenter, geohashEncode } from "../lib/geohash";
import { assertPublicHttpsUrl, safeErrorText } from "../lib/http";
import { headerSafe } from "../lib/notify";
import { networkOf } from "../lib/ratelimit";
import { extractWindGustLayer, formatCoordinate, getForecast, WeatherError } from "../lib/weather";
import { COOL_NIGHT, DENVER, mockOutbound, nwsHourly, nwsPoint, resetData, testEnv, weatherRoutes } from "./helpers";

const NOW = Date.parse("2026-07-15T03:15:00Z") / 1000;
const START = NOW - 900;
const GRID = "https://api.weather.gov/gridpoints/BOU/62,60";

beforeEach(resetData);
afterEach(() => {
  vi.restoreAllMocks();
});

describe("weather", () => {
  it("fetches once per neighbourhood per quarter hour, then serves from the cache", async () => {
    const calls = mockOutbound(weatherRoutes(START, COOL_NIGHT));
    const ctx = makeCtx(testEnv({ NWS_USER_AGENT: "breezebot-test/0.1 (generic-client)" }));
    const first = await getForecast(ctx, DENVER.latitude, DENVER.longitude, { nowEpoch: NOW });
    expect(first.timezone).toBe("America/Denver");
    expect(first.hours).toHaveLength(24);
    expect(first.hours[0]).toEqual({
      epoch: START, temperature_f: 64, wind_speed_mph: 5, wind_gust_mph: 5,
      wind_direction_deg: 315, rain_chance_pct: 0, dew_point_f: 41,
    });
    expect(calls.map((call) => call.url)).toEqual([
      "https://api.weather.gov/points/39.7392,-104.9903",
      `${GRID}/forecast/hourly`,
    ]);
    expect(calls[0]?.headers.get("User-Agent")).toBe("breezebot-test/0.1 (generic-client)");

    // A neighbour a few hundred metres away, a minute later: no new requests.
    await getForecast(ctx, DENVER.latitude + 0.002, DENVER.longitude, { nowEpoch: NOW + 60 });
    expect(calls).toHaveLength(2);
    expect((await env.CACHE.list({ prefix: "wx:" })).keys.map((key) => key.name)).toEqual([
      `wx:${geohashEncode(DENVER.latitude, DENVER.longitude)}:${Math.floor(NOW / 900)}`,
    ]);
  });

  it("reads a calm hour as having no wind direction, not as wind from the north", async () => {
    mockOutbound({
      ...weatherRoutes(START, COOL_NIGHT),
      [`${GRID}/forecast/hourly`]: nwsHourly(START, COOL_NIGHT, { windSpeed: "0 mph", windDirection: "" }),
    });
    const { hours } = await getForecast(makeCtx(testEnv()), DENVER.latitude, DENVER.longitude, { nowEpoch: NOW });
    expect(hours[0]).toMatchObject({ wind_speed_mph: 0, wind_direction_deg: null });
  });

  it("asks about the point again when the weather service has redrawn its grid", async () => {
    mockOutbound(weatherRoutes(START, COOL_NIGHT));
    const ctx = makeCtx(testEnv());
    await getForecast(ctx, DENVER.latitude, DENVER.longitude, { nowEpoch: NOW });
    vi.restoreAllMocks();
    const moved = `${GRID.replace("62,60", "63,61")}/forecast/hourly`;
    const calls = mockOutbound({
      "https://api.weather.gov/points/": { properties: { forecastHourly: moved, timeZone: "America/Denver" } },
      [`${GRID}/forecast/hourly`]: () => new Response("gone", { status: 404 }),
      [moved]: nwsHourly(START, COOL_NIGHT.map((temp) => temp + 1)),
    });
    // Late enough that the last forecast can't stand in.
    const later = { nowEpoch: NOW + 1800 };
    expect((await getForecast(ctx, DENVER.latitude, DENVER.longitude, later)).hours[0]?.temperature_f).toBe(65);
    expect(calls.map((call) => call.url)).toEqual([
      `${GRID}/forecast/hourly`, "https://api.weather.gov/points/39.7392,-104.9903", moved,
    ]);
    // And the new address is the one it remembers.
    await getForecast(ctx, DENVER.latitude, DENVER.longitude, { nowEpoch: NOW + 5400 });
    expect(calls.slice(3).map((call) => call.url)).toEqual([moved]);
  });

  it("asks only once when the same grid cell stays missing", async () => {
    const calls = mockOutbound({
      ...weatherRoutes(START, COOL_NIGHT),
      [`${GRID}/forecast/hourly`]: () => new Response("gone", { status: 404 }),
    });
    await expect(getForecast(makeCtx(testEnv()), DENVER.latitude, DENVER.longitude, { nowEpoch: NOW })).rejects.toThrow("HTTP 404");
    expect(calls.filter((call) => call.url.includes("/forecast/hourly"))).toHaveLength(1);
  });

  it("falls back to the last quarter hour's forecast when the service fails", async () => {
    mockOutbound(weatherRoutes(START, COOL_NIGHT));
    const ctx = makeCtx(testEnv());
    await getForecast(ctx, DENVER.latitude, DENVER.longitude, { nowEpoch: NOW });
    vi.restoreAllMocks();
    mockOutbound({ "https://api.weather.gov/": () => new Response("down", { status: 500 }) });
    const stale = await getForecast(ctx, DENVER.latitude, DENVER.longitude, { nowEpoch: NOW + 900 });
    expect(stale.hours[0]?.temperature_f).toBe(64);
    // Two quarter hours on, there is nothing recent enough left to stand in.
    await expect(getForecast(ctx, DENVER.latitude, DENVER.longitude, { nowEpoch: NOW + 1800 })).rejects.toThrow(WeatherError);
  });

  it("merges real gusts from the grid when asked, converting from km/h", async () => {
    const iso = new Date(START * 1000).toISOString().replace(".000Z", "+00:00");
    const calls = mockOutbound({
      "https://api.weather.gov/points/": nwsPoint(),
      [`${GRID}/forecast/hourly`]: nwsHourly(START, COOL_NIGHT),
      [GRID]: {
        properties: {
          temperature: { values: [{ validTime: `${iso}/PT1H`, value: 20 }] },
          windGust: { uom: "wmoUnit:km_h-1", values: [{ validTime: `${iso}/PT2H`, value: 40 }] },
        },
      },
    });
    const ctx = makeCtx(testEnv());
    const plain = await getForecast(ctx, DENVER.latitude, DENVER.longitude, { nowEpoch: NOW });
    expect(plain.hours[0]?.wind_gust_mph).toBe(5);
    expect(calls).toHaveLength(2);
    const gusty = await getForecast(ctx, DENVER.latitude, DENVER.longitude, { nowEpoch: NOW, gusts: true });
    expect(gusty.hours[0]?.wind_gust_mph).toBeCloseTo(24.85, 1);
    expect(gusty.hours[2]?.wind_gust_mph).toBe(5);
    expect(calls).toHaveLength(3);
  });

  it("explains a place the weather service does not cover, without naming it", async () => {
    mockOutbound({ "https://api.weather.gov/": () => new Response("{}", { status: 404 }) });
    const attempt = getForecast(makeCtx(testEnv()), 48.8566, 2.3522, { nowEpoch: NOW });
    await expect(attempt).rejects.toThrow("only covers the United States");
    await expect(attempt).rejects.not.toThrow(/48\.85/);
  });

  it("formats coordinates the way the service accepts them", () => {
    expect(formatCoordinate(39.7400000001)).toBe("39.74");
    expect(formatCoordinate(-104.99034)).toBe("-104.9903");
    expect(formatCoordinate(40)).toBe("40");
  });

  it("finds the gust layer without parsing the rest of the grid", () => {
    const text = JSON.stringify({ properties: { a: { values: ["}{"] }, windGust: { uom: "x", values: [1] }, z: {} } });
    expect(extractWindGustLayer(text)).toEqual({ uom: "x", values: [1] });
    expect(extractWindGustLayer("{}")).toBeNull();
  });
});

describe("air quality", () => {
  const AIRNOW = "https://www.airnowapi.org/";
  const PURPLEAIR = "https://api.purpleair.com/";
  const OPEN_METEO = "https://air-quality-api.open-meteo.com/";
  const here = { nowEpoch: NOW };

  it("tries AirNow, then PurpleAir, then Open-Meteo, using only the keys the deployment has", async () => {
    const calls = mockOutbound({
      [AIRNOW]: () => new Response("[]"),
      [PURPLEAIR]: { fields: ["sensor_index", "pm2.5_cf_1", "humidity"], data: [[1, 10, 40], [2, 30, 40], [3, 20, 40]] },
      [OPEN_METEO]: { current: { us_aqi: 17 }, hourly: { time: [], us_aqi: [] } },
    });
    const both = makeCtx(testEnv({ AIRNOW_API_KEY: "airnow-key", PURPLEAIR_API_KEY: "purple-key" }));
    const reading = await getAqi(both, DENVER.latitude, DENVER.longitude, here);
    // Median sensor: 0.52 * 20 - 0.086 * 40 + 5.75 = 12.71 µg/m³.
    expect(reading).toMatchObject({ source: "purpleair", aqi: pm25ToAqi(12.71), pollutant: "PM2.5" });
    expect(calls.map((call) => new URL(call.url).host)).toEqual(["www.airnowapi.org", "api.purpleair.com"]);
    expect(calls[1]?.headers.get("X-API-Key")).toBe("purple-key");

    await resetData();
    const keyless = await getAqi(makeCtx(testEnv()), DENVER.latitude, DENVER.longitude, here);
    expect(keyless).toMatchObject({ source: "open_meteo", aqi: 17 });
  });

  it("asks about the middle of the neighbourhood, and caches the answer for it", async () => {
    const calls = mockOutbound({ [AIRNOW]: [{ ParameterName: "O3", AQI: 61 }, { ParameterName: "PM2.5", AQI: 38 }] });
    const ctx = makeCtx(testEnv({ AIRNOW_API_KEY: "airnow-key" }));
    const reading = await getAqi(ctx, DENVER.latitude, DENVER.longitude, here);
    expect(reading).toMatchObject({ source: "airnow", aqi: 61, pollutant: "O3" });
    const asked = new URL(calls[0]?.url as string).searchParams;
    const centre = geohashCenter(geohashEncode(DENVER.latitude, DENVER.longitude));
    expect(asked.get("latitude")).toBe(centre.latitude.toFixed(4));
    expect(asked.get("latitude")).not.toBe(DENVER.latitude.toFixed(4));
    await getAqi(ctx, DENVER.latitude + 0.001, DENVER.longitude, { nowEpoch: NOW + 60 });
    expect(calls).toHaveLength(1);
  });

  it("keeps API keys and locations out of its error messages, and backs off a failing source", async () => {
    const calls = mockOutbound({ [AIRNOW]: () => new Response("no", { status: 403 }), [OPEN_METEO]: () => new Response("no", { status: 500 }) });
    const ctx = makeCtx(testEnv({ AIRNOW_API_KEY: "secret-airnow-key" }));
    const failure = await getAqi(ctx, DENVER.latitude, DENVER.longitude, here).catch((error) => error);
    expect(failure).toBeInstanceOf(AqiUnavailable);
    expect(failure.message).toBe("AirNow rejected the API key (HTTP 403); Open-Meteo returned HTTP 500");
    await expect(getAqi(ctx, DENVER.latitude, DENVER.longitude, here)).rejects.toThrow(AqiUnavailable);
    expect(calls).toHaveLength(2);
  });

  it("converts PM2.5 to AQI on the 2024 breakpoints and names the bands", () => {
    expect([0, 9.0, 9.1, 35.4, 35.5, 55.4, 125.4, 225.4, 400].map(pm25ToAqi)).toEqual([0, 50, 51, 100, 101, 150, 200, 300, 500]);
    expect([0, 50, 51, 150, 151, 301].map(aqiCategory)).toEqual([
      "good", "good", "moderate", "unhealthy for sensitive groups", "unhealthy", "hazardous",
    ]);
  });
});

describe("guards", () => {
  it("allows only public https hosts for anything a user can point the Worker at", () => {
    const refused = [
      "http://example.com", "https://127.0.0.1", "https://[::ffff:10.0.0.1]", "https://169.254.169.254",
      "https://017700000001", "https://localhost.", "https://router.lan", "https://db.internal", "https://example.com:444",
      "https://a:b@example.com", "", 7, null, "example.com",
    ];
    for (const value of refused) expect(() => assertPublicHttpsUrl(value, "url"), String(value)).toThrow();
    expect(assertPublicHttpsUrl("https://ntfy.example.com/topic", "url").hostname).toBe("ntfy.example.com");
    expect(() => assertPublicHttpsUrl(`https://example.com/${"a".repeat(300)}`, "url", 200)).toThrow("too long");
  });

  it("encodes titles so they are safe as header values", () => {
    expect(headerSafe("Open the windows")).toBe("Open the windows");
    expect(headerSafe("Open: Kid's\r\nX-Injected: 1")).toBe("Open: Kid's X-Injected: 1");
    expect(headerSafe("Open: Señor's room")).toBe("=?UTF-8?B?T3BlbjogU2XDsW9yJ3Mgcm9vbQ==?=");
  });

  it("takes addresses and URLs out of anything that gets logged", () => {
    const text = safeErrorText(new Error("fetch https://api.example.com/x?API_KEY=abc failed for sam@example.com"));
    expect(text).toBe("Error: fetch [url] failed for [address]");
  });

  it("reduces an IPv6 address to its connection, however it is written", () => {
    expect(networkOf("2001:db8:1:2:3:4:5:6")).toBe("2001:db8:1:2::/64");
    expect(networkOf("2001:0DB8:0001:0002::9")).toBe("2001:db8:1:2::/64");
    expect(networkOf("2001:db8::1")).toBe("2001:db8:0:0::/64");
    expect(networkOf("fe80::1%eth0")).toBe("fe80:0:0:0::/64");
    expect(networkOf("::ffff:203.0.113.9")).toBe("203.0.113.9");
    expect(networkOf("203.0.113.9")).toBe("203.0.113.9");
    expect(networkOf("unknown")).toBe("unknown");
  });

  it("compares secrets in constant time and hashes cells consistently", async () => {
    expect(await timingSafeEqual("abc", "abc")).toBe(true);
    expect(await timingSafeEqual("abc", "abd")).toBe(false);
    expect(await timingSafeEqual("abc", "abcd")).toBe(false);
    expect(geohashEncode(57.64911, 10.40744, 11)).toBe("u4pruydqqvj");
    const centre = geohashCenter("u4pru");
    expect(geohashEncode(centre.latitude, centre.longitude)).toBe("u4pru");
  });
});
