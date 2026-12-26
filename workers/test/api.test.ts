/**
 * The settings, status, history and notification endpoints, called the way
 * the web app calls them, against a real (local) D1 and KV.
 */
import { env } from "cloudflare:workers";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  api,
  COOL_NIGHT,
  DENVER,
  mockOutbound,
  pushSubscription,
  resetData,
  signIn,
  testEnv,
  vapidSettings,
  weatherRoutes,
} from "./helpers";

// 21:15 on a Tuesday evening in Denver.
const EVENING = new Date("2026-07-14T21:15:00-06:00").getTime();
const FORECAST_START = new Date("2026-07-14T21:00:00-06:00").getTime() / 1000;
const OPEN_METEO = "https://air-quality-api.open-meteo.com/";
const CENSUS = "https://geocoding.geo.census.gov/";

let cookie: string;
let userId: string;

beforeEach(async () => {
  await resetData();
  const session = await signIn("sam@example.com");
  cookie = session.cookie;
  userId = session.user.id;
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

const get = (path: string, options = {}) => api("GET", path, { cookie, ...options });
const put = (body: unknown, options = {}) => api("PUT", "/api/preferences", { cookie, body, ...options });
const post = (path: string, body: unknown = {}, options = {}) => api("POST", path, { cookie, body, ...options });

async function saveDenver(): Promise<void> {
  const res = await put({ location: { address: "1 Example Plaza, Denver, CO", ...DENVER } });
  expect(res.status).toBe(200);
}

describe("preferences", () => {
  it("starts a new account with the defaults and nothing switched on", async () => {
    const prefs = (await (await get("/api/preferences")).json()) as any;
    expect(prefs.location).toBeNull();
    expect(prefs.onboarded).toBe(false);
    expect(prefs.can_save).toBe(true);
    // The starter week varies by day, so it matches no preset; the self-hosted backend says the same.
    expect(prefs.preset).toBe("custom");
    expect(Object.keys(prefs.schedule)).toEqual(["mon", "tue", "wed", "thu", "fri", "sat", "sun"]);
    expect(prefs.gating).toEqual({
      max_dew_point_f: null, max_aqi: null, aqi_provider: "auto", airnow_key_set: false, purpleair_key_set: false,
    });
    expect(prefs.indoor).toEqual({ source: "manual", temperature_f: null, updated_at: null, default_f: 71 });
    expect(prefs.notifications).toEqual({
      services: [],
      available: ["ntfy"], // Neither web push nor email is set up in this environment.
      ntfy_topic: null,
      ntfy_server: "https://ntfy.sh",
      pushover_configured: false,
      email: { to_addr: "sam@example.com" },
      web_push: { public_key: null, subscriptions: 0 },
    });
  });

  it("offers only the channels this deployment can deliver, plus any already chosen", async () => {
    const available = async (environment?: Parameters<typeof testEnv>[0]) =>
      ((await (await get("/api/preferences", environment ? { env: testEnv(environment) } : {})).json()) as any)
        .notifications.available;
    const email = { RESEND_API_KEY: "test-key", EMAIL_FROM: "BreezeBot <hello@example.com>" };
    expect(await available(email)).toEqual(["ntfy", "email"]);
    expect(await available({ ...(await vapidSettings()), ...email })).toEqual(["web_push", "ntfy", "email"]);
    // Chosen while mail was set up; still listed after it is gone, so it can be switched off.
    const saved = await put({ notifications: { services: ["email"] } }, { env: testEnv(email) });
    expect(saved.status).toBe(200);
    expect(await available()).toEqual(["ntfy", "email"]);
    expect((await put({ notifications: { services: [] } })).status).toBe(200);
    expect(await available()).toEqual(["ntfy"]);
  });

  it("saves a place given coordinates without asking anyone, and that ends onboarding", async () => {
    mockOutbound({}); // Any outbound request would fail the test.
    const res = await put({ location: { address: "1 Example Plaza", ...DENVER } });
    expect(res.status).toBe(200);
    const prefs = (await res.json()) as any;
    expect(prefs.location).toEqual({ address: "1 Example Plaza", ...DENVER });
    expect(prefs.onboarded).toBe(true);

    expect(((await (await get("/api/session")).json()) as any).needs_onboarding).toBe(false);
    const state = await env.DB.prepare("SELECT active FROM user_state WHERE user_id = ?1").bind(userId).first<{ active: number }>();
    expect(state?.active).toBe(1);
  });

  it("looks up coordinates and the time zone for a place given only as an address", async () => {
    const calls = mockOutbound({
      [CENSUS]: { result: { addressMatches: [{ matchedAddress: "1 EXAMPLE PLZ, DENVER, CO", coordinates: { x: -104.9903, y: 39.7392 } }] } },
      ...weatherRoutes(FORECAST_START, COOL_NIGHT),
    });
    const prefs = (await (await put({ location: { address: "1 Example Plaza, Denver" } })).json()) as any;
    expect(prefs.location).toEqual({ address: "1 Example Plaza, Denver", ...DENVER });
    expect(calls.map((call) => new URL(call.url).host)).toEqual(["geocoding.geo.census.gov", "api.weather.gov"]);
    expect(calls[1]?.headers.get("User-Agent")).toBe("BreezeBot (https://github.com/myklob/breezebot)");
  });

  it("changes only what is sent, and replaces a place outright when it moves", async () => {
    await saveDenver();
    const prefs = (await (await put({
      warnings: { warn_on_rain: true },
      schedule: { sat: { home_all_day: true } },
      location: { latitude: 40.0, longitude: -105.27, timezone: "America/Denver" },
    })).json()) as any;
    expect(prefs.warnings).toMatchObject({ warn_on_rain: true, warn_on_gusts: false, max_rain_chance_pct: 20 });
    expect(prefs.schedule.sat.home_all_day).toBe(true);
    expect(prefs.location).toEqual({ address: null, latitude: 40.0, longitude: -105.27, timezone: "America/Denver" });
  });

  it("applies a preset, and calls the numbers custom once they are hand-edited", async () => {
    const cool = (await (await put({ preset: "cool_sleeper" })).json()) as any;
    expect(cool.preset).toBe("cool_sleeper");
    const presets = (await (await get("/api/presets")).json()) as any;
    const preset = presets.presets.find((p: any) => p.key === "cool_sleeper");
    expect(cool.schedule.mon.target_f).toBe(preset.target_f);
    expect(cool.comfort_floor.min_indoor_f).toBe(preset.min_indoor_f);

    const edited = (await (await put({ comfort_floor: { min_indoor_f: 61.5 } })).json()) as any;
    expect(edited.preset).toBe("custom");
    expect((await put({ preset: "no_such_preset" })).status).toBe(422);
  });

  it("answers 422 with a readable reason and saves nothing when anything is invalid", async () => {
    await saveDenver();
    const before = await (await get("/api/preferences")).text();
    const bad: unknown[] = [
      { warnings: { warn_on_rain: true }, schedule: { mon: { target_f: 500 } } },
      { location: { latitude: 95, longitude: 0 } },
      { location: { timezone: "Mars/Olympus" } },
      { windows: "all of them" },
      { notifications: { services: ["pushover"] } },
      { notifications: { services: ["ntfy"] } },
      { notifications: { services: ["web_push"] } },
      { notifications: { services: ["email"] } },
      { notifications: { ntfy_topic: "has spaces/and?stuff" } },
      { onboarded: "yes" },
    ];
    for (const body of bad) {
      const res = await put(body);
      expect(res.status, JSON.stringify(body)).toBe(422);
      expect(((await res.json()) as any).detail).toEqual(expect.any(String));
    }
    expect(await (await get("/api/preferences")).text()).toBe(before);
  });

  it("only sends ntfy messages to public https servers", async () => {
    const refused = [
      "http://ntfy.example.com", "https://127.0.0.1", "https://[::1]", "https://localhost", "https://10.0.0.5",
      "https://0x7f.1", "https://2130706433", "https://printer.local", "https://intranet", "https://ntfy.example.com:8443",
      "https://user:pw@ntfy.example.com", "https://ntfy.example.com/some/path", "ftp://ntfy.example.com", "javascript:alert(1)",
    ];
    for (const server of refused) {
      const res = await put({ notifications: { services: ["ntfy"], ntfy_topic: "breezebot-test", ntfy_server: server } });
      expect(res.status, server).toBe(422);
    }
    const ok = await put({ notifications: { services: ["ntfy"], ntfy_topic: "breezebot-test", ntfy_server: "https://ntfy.example.com/" } });
    expect(((await ok.json()) as any).notifications).toMatchObject({
      services: ["ntfy"], ntfy_topic: "breezebot-test", ntfy_server: "https://ntfy.example.com",
    });
  });

  it("does not take per-user air-quality keys, and reports the deployment's own", async () => {
    expect((await put({ gating: { airnow_api_key: "user-supplied" } })).status).toBe(422);
    const res = await put({ gating: { max_aqi: 100, airnow_api_key: "", purpleair_api_key: null } }, { env: testEnv({ AIRNOW_API_KEY: "deployment-key" }) });
    const prefs = (await res.json()) as any;
    expect(prefs.gating).toMatchObject({ max_aqi: 100, airnow_key_set: true, purpleair_key_set: false });
    expect(JSON.stringify(prefs)).not.toContain("deployment-key");
  });

  it("needs an address or coordinates for a first place", async () => {
    expect((await put({ location: {} })).status).toBe(422);
    expect((await put({ location: { timezone: "America/Denver" } })).status).toBe(422);
    expect((await put({ location: { latitude: 39.7 } })).status).toBe(422);
  });

  it("marks setup as finished", async () => {
    const prefs = (await (await put({ onboarded: true })).json()) as any;
    expect(prefs.onboarded).toBe(true);
    expect(prefs.location).toBeNull();
  });

  it("keeps both of two saves that overlap", async () => {
    const results = await Promise.all([
      put({ warnings: { warn_on_rain: true } }),
      put({ warnings: { warn_on_gusts: true } }),
      put({ prefs: { hysteresis_f: 4 } }),
    ]);
    expect(results.map((r) => r.status)).toEqual([200, 200, 200]);
    const prefs = (await (await get("/api/preferences")).json()) as any;
    expect(prefs.warnings).toMatchObject({ warn_on_rain: true, warn_on_gusts: true });
    expect(prefs.prefs.hysteresis_f).toBe(4);
  });

  it("limits the size of a request body and insists on a JSON object", async () => {
    expect((await put(JSON.stringify({ windows: "x".repeat(70_000) }))).status).toBe(413);
    expect((await put("{not json")).status).toBe(400);
    expect((await put("[1, 2]")).status).toBe(400);
  });
});

describe("status", () => {
  it("says only that setup is needed until there is a place", async () => {
    expect(await (await get("/api/status")).json()).toEqual({ needs_onboarding: true, version: "0.2.0" });
  });

  it("returns the decision and everything behind it, on the house's clock", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(EVENING);
    await saveDenver();
    await post("/api/indoor-temp", { temperature_f: 78 });
    const calls = mockOutbound({
      ...weatherRoutes(FORECAST_START, COOL_NIGHT),
      [OPEN_METEO]: { current: { us_aqi: 42 }, hourly: { time: ["2026-07-15T04:00"], us_aqi: [55] } },
    });

    const status = (await (await get("/api/status")).json()) as any;
    expect(status).toMatchObject({
      needs_onboarding: false,
      version: "0.2.0",
      now: "2026-07-14T21:15:00-06:00",
      timezone: "America/Denver",
      indoor: { temperature_f: 78, source: "ManualSource", updated_at: "2026-07-14T21:15:00-06:00" },
      outdoor: {
        ts: "2026-07-14T21:00:00-06:00", temp_f: 64, dew_point_f: 41, wind_mph: 5, gust_mph: 5,
        wind_dir_deg: 315, rain_pct: 0, aqi: 42, aqi_source: "open_meteo", aqi_category: "good",
      },
      today: { weekday: "tue" },
      decision: { action: "open", cause: "cooling", title: "Open the windows", windows: [{ id: "all", name: "All windows" }] },
      windows_state: { last_action: null, since: null, open_windows: [] },
      problems: [],
      location: { address: "1 Example Plaza, Denver, CO", latitude: DENVER.latitude, longitude: DENVER.longitude },
    });
    expect(status.decision.reason).toContain("64.0°F");
    expect(status.decision.body).toContain(status.decision.reason);
    expect(status.forecast).toHaveLength(24);
    expect(status.forecast[1]).toMatchObject({ ts: "2026-07-14T22:00:00-06:00", temp_f: 62, aqi: 55 });
    expect(status.timeline).toHaveLength(24);
    expect(status.timeline[0]).toMatchObject({ ts: "2026-07-14T21:00:00-06:00", outdoor_f: 64, indoor_f: 78 });

    // The weather service is asked about the house; the air-quality service
    // about the middle of its neighbourhood, never the house itself.
    const airQuality = calls.find((call) => call.url.startsWith(OPEN_METEO)) as { url: string };
    expect(airQuality.url).not.toContain("39.7392");
    expect(new URL(airQuality.url).searchParams.get("latitude")).toMatch(/^39\.7\d+/);

    // A second look inside the same quarter hour comes from the cache.
    const before = calls.length;
    await get("/api/status");
    expect(calls.length).toBe(before);
  });

  it("degrades to 'no forecast' with a reason when the weather service is down", async () => {
    await saveDenver();
    mockOutbound({ "https://api.weather.gov/": () => new Response("down", { status: 503 }) });
    const status = (await (await get("/api/status")).json()) as any;
    expect(status.outdoor).toBeNull();
    expect(status.forecast).toEqual([]);
    expect(status.timeline).toEqual([]);
    expect(status.decision).toMatchObject({ action: "wait_until", cause: "no_forecast" });
    expect(status.problems).toEqual([{ source: "weather", message: "The National Weather Service returned HTTP 503." }]);
    expect(status.timezone).toBe("America/Denver");
  });

  it("mentions an air-quality failure only to someone who gates on it", async () => {
    await saveDenver();
    mockOutbound({
      ...weatherRoutes(Math.floor(Date.now() / 3600_000) * 3600, COOL_NIGHT),
      [OPEN_METEO]: () => new Response("down", { status: 500 }),
    });
    expect(((await (await get("/api/status")).json()) as any).problems).toEqual([]);
    await env.CACHE.delete((await env.CACHE.list({ prefix: "aqi:" })).keys[0]?.name ?? "none");
    await put({ gating: { max_aqi: 100 } });
    const gated = (await (await get("/api/status")).json()) as any;
    expect(gated.problems).toEqual([{ source: "air_quality", message: "Open-Meteo returned HTTP 500" }]);
    expect(gated.outdoor.aqi).toBeNull();
  });
});

describe("location lookup and indoor temperature", () => {
  it("resolves an address and checks the forecast covers it, saving nothing", async () => {
    mockOutbound({
      [CENSUS]: { result: { addressMatches: [{ matchedAddress: "1 EXAMPLE PLZ, DENVER, CO, 80202", coordinates: { x: -104.9903, y: 39.7392 } }] } },
      ...weatherRoutes(FORECAST_START, COOL_NIGHT),
    });
    const res = await post("/api/location/lookup", { address: "1 Example Plaza, Denver" });
    expect(await res.json()).toEqual({
      matched_address: "1 EXAMPLE PLZ, DENVER, CO, 80202", ...DENVER, forecast_available: true, detail: null,
    });
    expect(((await (await get("/api/preferences")).json()) as any).location).toBeNull();
  });

  it("answers 422 for an address nobody can find, and flags places without a forecast", async () => {
    mockOutbound({ [CENSUS]: { result: { addressMatches: [] } } });
    expect((await post("/api/location/lookup", { address: "nowhere at all" })).status).toBe(422);
    expect((await post("/api/location/lookup", { address: "x" })).status).toBe(422);
    expect((await post("/api/location/lookup", { address: "y".repeat(300) })).status).toBe(422);

    vi.restoreAllMocks();
    mockOutbound({
      [CENSUS]: { result: { addressMatches: [{ matchedAddress: "SOMEWHERE", coordinates: { x: 2.35, y: 48.86 } }] } },
      "https://api.weather.gov/": () => new Response("{}", { status: 404 }),
    });
    const abroad = (await (await post("/api/location/lookup", { address: "somewhere abroad" })).json()) as any;
    expect(abroad).toMatchObject({ forecast_available: false, timezone: null });
    expect(abroad.detail).toContain("only covers the United States");
  });

  it("stores a hand-entered indoor temperature", async () => {
    await saveDenver();
    expect(await (await post("/api/indoor-temp", { temperature_f: 74.5 })).json()).toEqual({ ok: true, indoor_f: 74.5 });
    const prefs = (await (await get("/api/preferences")).json()) as any;
    expect(prefs.indoor.temperature_f).toBe(74.5);
    expect(prefs.indoor.updated_at).toMatch(/-0[67]:00$/);
    for (const temperature_f of [150, -50, "warm", null, Number.NaN]) {
      expect((await post("/api/indoor-temp", { temperature_f })).status).toBe(422);
    }
  });
});

describe("history", () => {
  async function record(ts: string, action: string, notified: boolean, windows: string[] = []): Promise<void> {
    await env.DB.prepare(
      `INSERT INTO decisions (user_id, ts, ts_epoch, action, cause, title, reason, windows, indoor_f, outdoor_f, notified)
       VALUES (?1, ?2, ?3, ?4, 'cooling', 'Title', 'Reason', ?5, 78, 64, ?6)`,
    ).bind(userId, ts, Math.floor(Date.parse(ts) / 1000), action, JSON.stringify(windows), notified ? 1 : 0).run();
  }

  it("lists events newest first with the summary the app shows", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-07-16T12:00:00-06:00"));
    await record("2026-06-01T21:00:00-06:00", "open", true); // Older than the window asked for.
    await record("2026-07-14T21:00:00-06:00", "open", true, ["all"]);
    await record("2026-07-15T02:00:00-06:00", "wait_until", false);
    await record("2026-07-15T06:30:00-06:00", "close", true);
    await record("2026-07-15T21:30:00-06:00", "open", true, ["all"]);

    const history = (await (await get("/api/history?days=30")).json()) as any;
    expect(history.days).toBe(30);
    expect(history.events.map((e: any) => e.ts)).toEqual([
      "2026-07-15T21:30:00-06:00", "2026-07-15T06:30:00-06:00", "2026-07-15T02:00:00-06:00", "2026-07-14T21:00:00-06:00",
    ]);
    expect(history.events[3]).toEqual({
      ts: "2026-07-14T21:00:00-06:00", action: "open", cause: "cooling", title: "Title", reason: "Reason",
      windows: ["all"], indoor_f: 78, outdoor_f: 64, notified: true,
    });
    expect(history.summary).toEqual({
      days: 30, open_notifications: 2, close_notifications: 1, nights_with_cooling: 2,
      // 21:00 to the close at 06:30, then 21:30 until they left at 07:30.
      open_hours: 19.5,
    });
    expect(((await (await get("/api/history")).json()) as any).days).toBe(30);
    expect(((await (await get("/api/history?days=365")).json()) as any).events).toHaveLength(5);
  });

  it("adds up every notification of the period, however long the list", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-07-16T12:00:00-06:00"));
    const first = Date.parse("2025-09-01T21:00:00-06:00") / 1000;
    const rows: D1PreparedStatement[] = [];
    for (let n = 0; n < 300; n++) {
      for (const [hours, action] of [[0, "open"], [6, "close"]] as const) {
        const epoch = first + n * 86400 + hours * 3600;
        rows.push(env.DB.prepare(
          `INSERT INTO decisions (user_id, ts, ts_epoch, action, windows, notified) VALUES (?1, ?2, ?3, ?4, '[]', 1)`,
        ).bind(userId, `${new Date((epoch - 6 * 3600) * 1000).toISOString().slice(0, 19)}-06:00`, epoch, action));
      }
    }
    await env.DB.batch(rows);
    const history = (await (await get("/api/history?days=365")).json()) as any;
    expect(history.events).toHaveLength(500);
    expect(history.summary).toEqual({
      days: 365, open_notifications: 300, close_notifications: 300, nights_with_cooling: 300, open_hours: 1800,
    });
  });

  it("only shows a user their own history, and checks `days`", async () => {
    await record("2026-07-14T21:00:00-06:00", "open", true);
    const other = await signIn("alex@example.com");
    const theirs = (await (await api("GET", "/api/history?days=365", { cookie: other.cookie })).json()) as any;
    expect(theirs.events).toEqual([]);
    expect(theirs.summary).toEqual({ days: 365, open_notifications: 0, close_notifications: 0, nights_with_cooling: 0, open_hours: 0 });
    for (const days of ["0", "366", "abc", "-1", "1.5", ""]) {
      expect((await get(`/api/history?days=${days}`)).status, days).toBe(422);
    }
  });
});

describe("push subscriptions and test notifications", () => {
  it("says 404 for the public key until web push is set up", async () => {
    expect((await get("/api/push/public-key")).status).toBe(404);
    expect((await post("/api/push/subscribe", pushSubscription())).status).toBe(409);
    const vapid = await vapidSettings();
    const res = await get("/api/push/public-key", { env: testEnv(vapid) });
    expect(await res.json()).toEqual({ public_key: vapid.VAPID_PUBLIC_KEY });
    // A key pair with nobody to contact is not a working setup.
    expect((await get("/api/push/public-key", { env: testEnv({ ...vapid, VAPID_SUBJECT: "" }) })).status).toBe(404);
  });

  it("registers, counts, replaces and removes browser subscriptions", async () => {
    const push = { env: testEnv(await vapidSettings()) };
    expect(await (await post("/api/push/subscribe", pushSubscription(), push)).json()).toEqual({ ok: true, added: true, total: 1 });
    expect(await (await post("/api/push/subscribe", pushSubscription(), push)).json()).toEqual({ ok: true, added: false, total: 1 });
    await post("/api/push/subscribe", pushSubscription("https://push.example.com/send/second"), push);
    const prefs = (await (await get("/api/preferences", push)).json()) as any;
    expect(prefs.notifications.web_push.subscriptions).toBe(2);

    const gone = await post("/api/push/unsubscribe", { endpoint: "https://push.example.com/send/second" });
    expect(await gone.json()).toEqual({ ok: true, removed: true });
    const again = await post("/api/push/unsubscribe", { endpoint: "https://push.example.com/send/second" });
    expect(await again.json()).toEqual({ ok: true, removed: false });
  });

  it("refuses endpoints and keys it could not safely send to later", async () => {
    const push = { env: testEnv(await vapidSettings()) };
    const good = pushSubscription() as any;
    const bad = [
      { ...good, endpoint: "http://push.example.com/send/abc" },
      { ...good, endpoint: "https://192.168.1.10/send" },
      { ...good, endpoint: "https://localhost/send" },
      { ...good, endpoint: `https://push.example.com/${"a".repeat(2100)}` },
      { ...good, endpoint: 42 },
      { ...good, keys: { ...good.keys, p256dh: "AAAA" } },
      { ...good, keys: { ...good.keys, auth: "not base64 at all!" } },
      { endpoint: good.endpoint },
    ];
    for (const body of bad) expect((await post("/api/push/subscribe", body, push)).status).toBe(422);
    expect((await env.DB.prepare("SELECT COUNT(*) AS n FROM push_subscriptions").first<{ n: number }>())?.n).toBe(0);
  });

  it("keeps at most ten subscriptions per account, dropping the oldest", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    const push = { env: testEnv(await vapidSettings()) };
    let last: any;
    for (let i = 0; i < 12; i++) {
      vi.setSystemTime(EVENING + i * 1000);
      last = await (await post("/api/push/subscribe", pushSubscription(`https://push.example.com/send/${i}`), push)).json();
    }
    expect(last).toEqual({ ok: true, added: true, total: 10 });
    const rows = await env.DB.prepare("SELECT endpoint FROM push_subscriptions ORDER BY created_at").all<{ endpoint: string }>();
    expect(rows.results[0]?.endpoint).toBe("https://push.example.com/send/2");
  });

  it("sends a test through the chosen channel and reports a dead one as 502", async () => {
    const none = await post("/api/notifications/test");
    expect(none.status).toBe(422);

    await put({ notifications: { services: ["ntfy"], ntfy_topic: "breezebot-test-topic" } });
    const calls = mockOutbound({ "https://ntfy.sh/": () => new Response("{}") });
    expect(await (await post("/api/notifications/test")).json()).toEqual({ ok: true, services: ["ntfy"] });
    expect(calls).toHaveLength(1);
    expect(calls[0]).toMatchObject({ url: "https://ntfy.sh/breezebot-test-topic", method: "POST" });
    expect(calls[0]?.headers.get("Title")).toBe("BreezeBot test");
    expect(calls[0]?.headers.get("Tags")).toBe("house");
    expect(new TextDecoder().decode(calls[0]?.body)).toBe("If you can read this, notifications are working.");

    vi.restoreAllMocks();
    mockOutbound({ "https://ntfy.sh/": () => new Response("no", { status: 500 }) });
    const failed = await post("/api/notifications/test");
    expect(failed.status).toBe(502);
    expect(await failed.json()).toEqual({ detail: "Could not send: ntfy: the ntfy server returned HTTP 500" });
  });

  it("does not follow a redirect from a notification server", async () => {
    await put({ notifications: { services: ["ntfy"], ntfy_topic: "breezebot-test-topic" } });
    const calls = mockOutbound({
      "https://ntfy.sh/": () => new Response(null, { status: 302, headers: { Location: "https://internal.example.net/" } }),
    });
    expect((await post("/api/notifications/test")).status).toBe(502);
    expect(calls).toHaveLength(1);
  });
});

describe("routing", () => {
  it("answers every /api path without the prefix too", async () => {
    await saveDenver();
    expect(await (await get("/preferences")).text()).toBe(await (await get("/api/preferences")).text());
    expect(((await (await get("/session")).json()) as any).authenticated).toBe(true);
    expect((await get("/history?days=7")).status).toBe(200);
    expect((await get("/presets")).status).toBe(200);
    expect(await (await post("/indoor-temp", { temperature_f: 70 })).json()).toEqual({ ok: true, indoor_f: 70 });
    expect((await get("/api/preferences/")).status).toBe(200);
  });

  it("serves the fixed answers", async () => {
    expect(await (await api("GET", "/healthz")).json()).toEqual({ ok: true, version: "0.2.0" });
    expect(await (await api("GET", "/api/savings")).json()).toEqual({ model: null, reason: "hosted" });
    const presets = (await (await api("GET", "/api/presets")).json()) as any;
    expect(presets.presets.map((p: any) => p.key)).toEqual(["comfort_first", "energy_saver", "cool_sleeper", "custom"]);
    expect(presets.presets[3]).toMatchObject({ target_f: null, min_indoor_f: null, band_f: null });
  });

  it("says 404 for unknown paths and 405 for the wrong method, as JSON, uncached", async () => {
    const missing = await api("GET", "/api/nope");
    expect(missing.status).toBe(404);
    const wrong = await api("POST", "/api/status", { cookie });
    expect(wrong.status).toBe(405);
    expect(wrong.headers.get("Allow")).toBe("GET, OPTIONS");
    const ok = await get("/api/preferences");
    expect(ok.headers.get("Cache-Control")).toBe("no-store");
    expect(ok.headers.get("Content-Type")).toBe("application/json; charset=utf-8");
  });

  it("hands anything else to the static assets when it serves the app", async () => {
    const assets = { fetch: async () => new Response("<!doctype html>", { headers: { "Content-Type": "text/html" } }) };
    const res = await api("GET", "/", { env: testEnv({ ASSETS: assets as unknown as Fetcher }) });
    expect(await res.text()).toBe("<!doctype html>");
  });
});
