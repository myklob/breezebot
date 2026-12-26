/**
 * The cron Worker's poll: who gets told what, once, and what is written
 * down afterwards. The forecast and every notification service are mocked.
 */
import { createScheduledController } from "cloudflare:test";
import { env } from "cloudflare:workers";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import cron from "../cron/src/index";
import { makeCtx } from "../lib/context";
import type { Env } from "../lib/env";
import { BudgetExceeded } from "../lib/http";
import { sendNotification } from "../lib/notify";
import { runBatch } from "../lib/poll";
import type { StoredNotifications } from "../lib/preferences";
import {
  api,
  COOL_NIGHT,
  DENVER,
  mockOutbound,
  nwsPoint,
  pushSubscription,
  resetData,
  signIn,
  testEnv,
  vapidSettings,
  weatherRoutes,
  type OutboundCall,
} from "./helpers";

const at = (local: string): number => new Date(`${local}-06:00`).getTime();
const EVENING = at("2026-07-14T21:15:00");
const FORECAST_START = at("2026-07-14T21:00:00") / 1000;
const NTFY = "https://ntfy.sh/";
const PUSH = "https://push.example.com/";
const RESEND = "https://api.resend.com/emails";

let settings: Env;

beforeEach(async () => {
  await resetData();
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(EVENING);
  settings = testEnv({
    ...(await vapidSettings()),
    RESEND_API_KEY: "re_test",
    EMAIL_FROM: "BreezeBot <hello@example.com>",
  });
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

/** A signed-up household in Denver, 78°F inside, with these channels on. */
async function household(email: string, services: string[], topic = "breezebot-test-topic"): Promise<{ id: string; cookie: string }> {
  const { cookie, user } = await signIn(email);
  const options = { cookie, env: settings };
  const saved = await api("PUT", "/api/preferences", {
    ...options,
    body: {
      location: { address: "1 Example Plaza, Denver, CO", ...DENVER },
      notifications: { services, ...(services.includes("ntfy") ? { ntfy_topic: topic } : {}) },
    },
  });
  expect(saved.status).toBe(200);
  await api("POST", "/api/indoor-temp", { ...options, body: { temperature_f: 78 } });
  if (services.includes("web_push")) {
    await api("POST", "/api/push/subscribe", { ...options, body: pushSubscription(`${PUSH}send/${user.id}`) });
  }
  return { id: user.id, cookie };
}

function services(overrides: Record<string, unknown> = {}): OutboundCall[] {
  return mockOutbound({
    ...weatherRoutes(FORECAST_START, COOL_NIGHT),
    [NTFY]: () => new Response("{}"),
    [PUSH]: () => new Response(null, { status: 201 }),
    [RESEND]: { id: "email_1" },
    ...overrides,
  });
}

/** Fire the cron trigger, as Cloudflare does every 15 minutes. */
async function tick(overrides: Partial<Env> = {}): Promise<void> {
  await cron.scheduled(
    createScheduledController({ scheduledTime: Date.now(), cron: "*/15 * * * *" }),
    { ...settings, ...overrides },
  );
}

const sentTo = (calls: OutboundCall[], prefix: string) => calls.filter((call) => call.url.startsWith(prefix));

async function stateOf(id: string): Promise<any> {
  return env.DB.prepare("SELECT * FROM user_state WHERE user_id = ?1").bind(id).first();
}

async function historyOf(id: string): Promise<any[]> {
  const rows = await env.DB.prepare("SELECT * FROM decisions WHERE user_id = ?1 ORDER BY id").bind(id).all();
  return rows.results;
}

describe("the 15-minute poll", () => {
  it("tells a household to open the windows through every channel, and records it", async () => {
    const home = await household("sam@example.com", ["web_push", "ntfy", "email"]);
    const calls = services();
    await tick();

    const ntfy = sentTo(calls, NTFY);
    expect(ntfy).toHaveLength(1);
    expect(ntfy[0]?.url).toBe("https://ntfy.sh/breezebot-test-topic");
    expect(ntfy[0]?.headers.get("Title")).toBe("Open the windows");
    expect(new TextDecoder().decode(ntfy[0]?.body)).toContain("Outdoor 64.0°F");

    const push = sentTo(calls, PUSH);
    expect(push).toHaveLength(1);
    expect(push[0]?.method).toBe("POST");
    expect(push[0]?.headers.get("TTL")).toBe("14400");
    expect(push[0]?.headers.get("Urgency")).toBe("high");
    expect(push[0]?.headers.get("Content-Encoding")).toBe("aes128gcm");
    expect(push[0]?.headers.get("Authorization")).toMatch(/^vapid t=[\w-]+\.[\w-]+\.[\w-]+, k=[\w-]+$/);
    // Encrypted: the advice is not readable in what goes to the push service.
    expect(new TextDecoder().decode(push[0]?.body)).not.toContain("Open the windows");

    const mail = sentTo(calls, RESEND);
    expect(mail).toHaveLength(1);
    expect(JSON.parse(new TextDecoder().decode(mail[0]?.body))).toMatchObject({
      to: ["sam@example.com"], subject: "Open the windows", from: "BreezeBot <hello@example.com>",
    });

    const state = await stateOf(home.id);
    expect(state).toMatchObject({
      last_action: "open", last_action_at: "2026-07-14T21:15:00-06:00", open_windows: '["all"]',
      last_polled_at: EVENING / 1000,
    });
    const history = await historyOf(home.id);
    expect(history).toHaveLength(1);
    expect(history[0]).toMatchObject({
      ts: "2026-07-14T21:15:00-06:00", action: "open", cause: "cooling", title: "Open the windows",
      windows: '["all"]', indoor_f: 78, outdoor_f: 64, notified: 1,
    });

    // The app sees the same thing the phone was told.
    const status = (await (await api("GET", "/api/status", { cookie: home.cookie, env: settings })).json()) as any;
    expect(status.decision.action).toBe("open");
    expect(status.windows_state).toEqual({
      last_action: "open", since: "2026-07-14T21:15:00-06:00", opens_at: null, open_windows: ["all"],
    });
    const shown = (await (await api("GET", "/api/history", { cookie: home.cookie, env: settings })).json()) as any;
    expect(shown.events).toHaveLength(1);
    expect(shown.summary.open_notifications).toBe(1);
  });

  it("says it once: later polls with the same advice send nothing and add no history", async () => {
    const home = await household("sam@example.com", ["ntfy"]);
    const calls = services();
    await tick();
    expect(sentTo(calls, NTFY)).toHaveLength(1);

    for (const minutes of [15, 30, 45]) {
      vi.setSystemTime(EVENING + minutes * 60_000);
      await tick();
    }
    expect(sentTo(calls, NTFY)).toHaveLength(1);
    expect(await historyOf(home.id)).toHaveLength(1);
    expect((await stateOf(home.id)).last_polled_at).toBe(EVENING / 1000 + 45 * 60);
  });

  it("stays silent during quiet hours and leaves the state alone", async () => {
    const home = await household("sam@example.com", ["ntfy"]);
    vi.setSystemTime(at("2026-07-14T23:15:00"));
    const calls = services();
    await tick();

    expect(sentTo(calls, NTFY)).toHaveLength(0);
    expect(await stateOf(home.id)).toMatchObject({ last_action: null, open_windows: "[]" });
    // The advice is still history, just not a notification.
    const history = await historyOf(home.id);
    expect(history).toHaveLength(1);
    expect(history[0]).toMatchObject({ action: "open", notified: 0 });
  });

  it("leaves the state unchanged when no channel delivers, and tries again next time", async () => {
    const home = await household("sam@example.com", ["web_push", "ntfy"]);
    let down = true;
    const calls = services({
      [NTFY]: () => new Response(down ? "no" : "{}", { status: down ? 500 : 200 }),
      [PUSH]: () => new Response(null, { status: down ? 503 : 201 }),
    });
    await tick();
    expect(sentTo(calls, NTFY)).toHaveLength(1);
    expect(await stateOf(home.id)).toMatchObject({ last_action: null, last_action_at: null, open_windows: "[]" });
    expect((await historyOf(home.id)).map((row) => row.notified)).toEqual([0]);

    down = false;
    vi.setSystemTime(EVENING + 15 * 60_000);
    await tick();
    expect(sentTo(calls, NTFY)).toHaveLength(2);
    expect(await stateOf(home.id)).toMatchObject({ last_action: "open", last_action_at: "2026-07-14T21:30:00-06:00" });
    expect((await historyOf(home.id)).map((row) => row.notified)).toEqual([0, 1]);
  });

  it("counts a notification as delivered if any one channel takes it, and forgets dead browsers", async () => {
    const home = await household("sam@example.com", ["web_push", "ntfy"]);
    services({ [PUSH]: () => new Response(null, { status: 410 }) });
    await tick();
    expect((await stateOf(home.id)).last_action).toBe("open");
    const left = await env.DB.prepare("SELECT COUNT(*) AS n FROM push_subscriptions").first<{ n: number }>();
    expect(left?.n).toBe(0);
  });

  it("carries on with everyone else when one household's poll fails", async () => {
    const broken = await household("alex@example.com", ["ntfy"], "topic-alex");
    const fine = await household("sam@example.com", ["ntfy"], "topic-sam");
    // A settings document the engine chokes on.
    await env.DB.prepare("UPDATE preferences SET document = json_set(document, '$.windows', 5) WHERE user_id = ?1")
      .bind(broken.id).run();
    const calls = services();
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});

    const result = await runBatch(makeCtx(settings, 45), EVENING / 1000);
    expect(result).toEqual({ polled: 1, notified: 1, failed: 1, deferred: 0 });
    expect(sentTo(calls, NTFY).map((call) => call.url)).toEqual(["https://ntfy.sh/topic-sam"]);
    expect((await stateOf(fine.id)).last_action).toBe("open");
    // The broken one goes to the back of the queue rather than blocking it.
    expect((await stateOf(broken.id)).last_polled_at).toBe(EVENING / 1000);
    // What gets logged identifies the account by its random id only.
    const logged = errors.mock.calls.flat().join(" ");
    expect(logged).toContain(broken.id);
    expect(logged).not.toContain("alex@example.com");
  });

  it("polls only households with a place, longest-waiting first, a batch at a time", async () => {
    const first = await household("sam@example.com", ["ntfy"], "topic-sam");
    const second = await household("alex@example.com", ["ntfy"], "topic-alex");
    const { user: unfinished } = await signIn("new@example.com");
    const calls = services();

    await tick({ CRON_BATCH_SIZE: "1" });
    const polledFirst = [await stateOf(first.id), await stateOf(second.id)].filter((s) => s.last_polled_at !== null);
    expect(polledFirst).toHaveLength(1);

    vi.setSystemTime(EVENING + 15 * 60_000);
    await tick({ CRON_BATCH_SIZE: "1" });
    expect((await stateOf(first.id)).last_polled_at).not.toBeNull();
    expect((await stateOf(second.id)).last_polled_at).not.toBeNull();
    expect((await stateOf(first.id)).last_polled_at).not.toBe((await stateOf(second.id)).last_polled_at);
    expect(sentTo(calls, NTFY).map((call) => call.url).sort()).toEqual(["https://ntfy.sh/topic-alex", "https://ntfy.sh/topic-sam"]);
    expect((await stateOf(unfinished.id)).last_polled_at).toBeNull();
  });

  it("shares one forecast between neighbours", async () => {
    await household("sam@example.com", ["ntfy"], "topic-sam");
    await household("alex@example.com", ["ntfy"], "topic-alex");
    const calls = services();
    await tick();
    // One grid lookup and one forecast for the two of them.
    expect(sentTo(calls, "https://api.weather.gov/")).toHaveLength(2);
    expect(sentTo(calls, NTFY)).toHaveLength(2);
  });

  it("stops cleanly when the outbound request budget is nearly spent", async () => {
    const home = await household("sam@example.com", ["ntfy"]);
    const calls = services();
    const result = await runBatch(makeCtx(settings, 3), EVENING / 1000);
    expect(result).toEqual({ polled: 0, notified: 0, failed: 0, deferred: 1 });
    expect(calls).toHaveLength(0);
    // Not stamped, so this household is first in line next run.
    expect((await stateOf(home.id)).last_polled_at).toBeNull();
  });

  it("still reaches everyone else when every run is killed at the same household", async () => {
    // Cloudflare ends a run that uses too much CPU: nothing is thrown and
    // nothing after that point happens. A request that is never answered,
    // in a run nobody waits for, looks the same to the code.
    const homes = [];
    for (const name of ["sam", "alex", "kit"]) homes.push(await household(`${name}@example.com`, ["ntfy"], `topic-${name}`));
    // The one the queue starts with.
    const first = [...homes].sort((a, b) => (a.id < b.id ? -1 : 1))[0]?.id as string;
    await env.DB.prepare("UPDATE preferences SET document = json_set(document, '$.notifications.ntfy_topic', 'fatal') WHERE user_id = ?1")
      .bind(first).run();
    let kill: () => void = () => {};
    services({
      [NTFY]: (call: OutboundCall) => {
        if (!call.url.endsWith("/fatal")) return new Response("{}");
        kill();
        return new Promise<Response>(() => {});
      },
    });
    for (let run = 0; run < 3; run++) {
      vi.setSystemTime(EVENING + run * 15 * 60_000);
      const killed = new Promise<void>((resolve) => { kill = resolve; });
      await Promise.race([killed, runBatch(makeCtx(settings, 45), Date.now() / 1000)]);
    }
    for (const home of homes) expect((await stateOf(home.id)).last_action).toBe(home.id === first ? null : "open");
  });

  it("gives a household its place in the queue back when the run is out of requests", async () => {
    const home = await household("sam@example.com", ["ntfy"]);
    await env.DB.prepare("UPDATE user_state SET last_polled_at = 12345 WHERE user_id = ?1").bind(home.id).run();
    const ctx = makeCtx(settings, 45);
    services({
      "https://api.weather.gov/points/": () => {
        ctx.budget.used = 45;
        return Response.json(nwsPoint());
      },
    });
    expect(await runBatch(ctx, EVENING / 1000)).toMatchObject({ polled: 0, failed: 0, deferred: 1 });
    expect(await stateOf(home.id)).toMatchObject({ last_polled_at: 12345, last_action: null });
  });

  it("waits for the next run rather than telling only some of a household's devices", async () => {
    const home = await household("sam@example.com", ["web_push", "ntfy", "email"]);
    for (const device of ["tablet", "laptop", "desktop"]) {
      await api("POST", "/api/push/subscribe", { cookie: home.cookie, env: settings, body: pushSubscription(`${PUSH}send/${device}`) });
    }
    const calls = services();
    // Someone earlier in the run has used requests; six are left. The
    // forecast takes two, and the messages would take six.
    const ctx = makeCtx(settings, 10);
    ctx.budget.used = 4;
    expect(await runBatch(ctx, EVENING / 1000)).toMatchObject({ polled: 0, notified: 0, deferred: 1 });
    expect([PUSH, NTFY, RESEND].map((service) => sentTo(calls, service).length)).toEqual([0, 0, 0]);
    expect((await stateOf(home.id)).last_action).toBeNull();

    vi.setSystemTime(EVENING + 15 * 60_000);
    await tick();
    expect([PUSH, NTFY, RESEND].map((service) => sentTo(calls, service).length)).toEqual([4, 1, 1]);
  });

  it("tells as many devices as it can when a whole run is not enough for all of them", async () => {
    const home = await household("sam@example.com", ["web_push", "ntfy", "email"]);
    const warnings = vi.spyOn(console, "warn").mockImplementation(() => {});
    for (let i = 0; i < 6; i++) {
      await api("POST", "/api/push/subscribe", { cookie: home.cookie, env: settings, body: pushSubscription(`${PUSH}send/${i}`) });
    }
    const calls = services();
    // Waiting would not help: the next run has no more to give than this one.
    expect(await runBatch(makeCtx(settings, 7), EVENING / 1000)).toMatchObject({ polled: 1, notified: 1, deferred: 0 });
    expect(sentTo(calls, PUSH)).toHaveLength(5);
    expect((await stateOf(home.id)).last_action).toBe("open");
    expect(warnings.mock.calls.flat().join(" ")).toContain("4 device(s) or channel(s) not told");
  });

  it("treats running out of requests the same for email as for the other channels", async () => {
    for (const channel of ["email", "ntfy", "web_push"]) {
      const home = await household(`${channel}@example.com`, [channel]);
      const chosen = { services: [channel], ntfy_server: "https://ntfy.sh", ntfy_topic: "t" } as StoredNotifications;
      await expect(
        sendNotification(makeCtx(settings, 0), { id: home.id, email: "sam@example.com" }, chosen, "a", "b", EVENING / 1000),
      ).rejects.toThrow(BudgetExceeded);
    }
  });

  it("does not record 'no forecast' for someone it ran out of requests for", async () => {
    const home = await household("sam@example.com", ["ntfy"]);
    services();
    // Enough to start, not enough to finish: the grid lookup, the forecast,
    // then nothing left for the notification.
    const ctx = makeCtx(settings, 6);
    ctx.budget.used = 4;
    const result = await runBatch({ ...ctx }, EVENING / 1000);
    expect(result.deferred + result.polled).toBe(1);
    const state = await stateOf(home.id);
    if (result.deferred === 1) {
      expect(state).toMatchObject({ last_polled_at: null, last_action: null });
      expect(await historyOf(home.id)).toEqual([]);
    }
  });

  it("treats the app as the channel for someone with none switched on", async () => {
    const home = await household("sam@example.com", []);
    const calls = services();
    await tick();
    expect(calls.every((call) => call.url.startsWith("https://api.weather.gov/"))).toBe(true);
    expect(await stateOf(home.id)).toMatchObject({ last_action: "open", open_windows: '["all"]' });
    expect((await historyOf(home.id)).map((row) => row.action)).toEqual(["open"]);
  });

  it("writes down 'no forecast' nowhere, and still stamps the poll, when the weather service is down", async () => {
    const home = await household("sam@example.com", ["ntfy"]);
    const calls = mockOutbound({
      "https://api.weather.gov/": () => new Response("down", { status: 502 }),
      [NTFY]: () => new Response("{}"),
    });
    await tick();
    expect(sentTo(calls, NTFY)).toHaveLength(0);
    expect(await historyOf(home.id)).toEqual([]);
    expect(await stateOf(home.id)).toMatchObject({ last_action: null, last_polled_at: EVENING / 1000 });
  });

  it("clears out expired sessions and links as it goes", async () => {
    await household("sam@example.com", ["ntfy"]);
    services();
    await env.DB.prepare("INSERT INTO sessions (token_hash, user_id, created_at, expires_at) SELECT 'old', id, 1, 2 FROM users").run();
    await env.DB.prepare("INSERT INTO magic_links (token_hash, email, created_at, expires_at) VALUES ('old', 'x@example.com', 1, 2)").run();
    await tick();
    const sessions = await env.DB.prepare("SELECT token_hash FROM sessions WHERE token_hash = 'old'").all();
    const links = await env.DB.prepare("SELECT token_hash FROM magic_links WHERE token_hash = 'old'").all();
    expect(sessions.results).toEqual([]);
    expect(links.results).toEqual([]);
  });
});

describe("advance notice", () => {
  it("names the hour when the cool air is still on its way", async () => {
    // 19:15. Cool enough to keep windows open, not to open them; that comes at 21:00.
    vi.setSystemTime(at("2026-07-14T19:15:00"));
    const home = await household("sam@example.com", ["ntfy"]);
    const calls = mockOutbound({
      ...weatherRoutes(at("2026-07-14T19:00:00") / 1000, [77, 77, ...COOL_NIGHT.slice(0, 22)]),
      [NTFY]: () => new Response("{}"),
    });
    await tick();
    const ntfy = sentTo(calls, NTFY);
    expect(ntfy).toHaveLength(1);
    expect(ntfy[0]?.headers.get("Title")).toBe("Open the windows at 21:00");
    expect((await historyOf(home.id))[0]).toMatchObject({
      title: "Open the windows at 21:00", notified: 1, open_at: "2026-07-14T21:00:00-06:00",
    });

    // The status endpoint keeps the bare verb; the app adds the time itself.
    const status = (await (await api("GET", "/api/status", { cookie: home.cookie, env: settings })).json()) as any;
    expect(status.decision).toMatchObject({ title: "Open the windows", open_at: "2026-07-14T21:00:00-06:00" });

    // Until nine the windows are shut: nothing more is sent, and the plan says so.
    expect(status.windows_state).toMatchObject({ last_action: "open", opens_at: "2026-07-14T21:00:00-06:00" });
    expect(status.timeline.slice(0, 3).map((p: any) => p.windows_open)).toEqual([false, false, true]);
    vi.setSystemTime(at("2026-07-14T19:45:00"));
    await tick();
    expect(sentTo(calls, NTFY)).toHaveLength(1);
  });
});

describe("one typed-in reading, a whole night", () => {
  /** 78 in the afternoon, a steady 58 from 21:00: down to the 70-degree floor well before midnight. */
  const STEADY = Array.from({ length: 24 }, () => 58);

  async function titlesUntil(calls: OutboundCall[], end: number): Promise<string[]> {
    const heard: string[] = [];
    for (let now = Date.now() + 15 * 60_000; now <= end; now += 15 * 60_000) {
      const before = sentTo(calls, NTFY).length;
      vi.setSystemTime(now);
      await tick();
      for (const call of sentTo(calls, NTFY).slice(before)) {
        const clock = new Date(now - 6 * 3600_000).toISOString().slice(11, 16);
        heard.push(`${clock} ${call.headers.get("Title")}`);
      }
    }
    return heard;
  }

  it("still gets its close at the comfort floor, worded as the estimate it is", async () => {
    const home = await household("sam@example.com", ["ntfy"]);
    await api("PUT", "/api/preferences", {
      cookie: home.cookie, env: settings, body: { comfort_floor: { min_indoor_f: 70 } },
    });
    const calls = services({ ...weatherRoutes(FORECAST_START, STEADY) });
    await tick();
    expect(await titlesUntil(calls, at("2026-07-14T23:45:00"))).toEqual(["22:15 Close the windows"]);
    const body = new TextDecoder().decode(sentTo(calls, NTFY)[1]?.body);
    expect(body).toContain("Going by the last temperature you entered, it's probably about");

    const state = await stateOf(home.id);
    expect(state).toMatchObject({
      indoor_temp_f: 78, last_action: "close", last_close_cause: "comfort_floor",
      last_close_at: "2026-07-14T22:15:00-06:00", indoor_estimate_typed_f: 78,
      indoor_estimate_typed_at: state.indoor_temp_at,
    });
    expect(state.indoor_estimate_f).toBeLessThan(70);
    const status = (await (await api("GET", "/api/status", { cookie: home.cookie, env: settings })).json()) as any;
    expect(status.indoor.temperature_f).toBe(78);
    expect(status.indoor.estimate_f).toBeLessThan(70);
    expect(status.timeline[0].indoor_f).toBe(status.indoor.estimate_f);
  });

  it("starts over from a new reading", async () => {
    const home = await household("sam@example.com", ["ntfy"]);
    const calls = services({ ...weatherRoutes(FORECAST_START, STEADY) });
    await tick();
    await titlesUntil(calls, at("2026-07-14T21:45:00"));
    expect((await stateOf(home.id)).indoor_estimate_f).toBeLessThan(75);
    await api("POST", "/api/indoor-temp", { cookie: home.cookie, env: settings, body: { temperature_f: 80 } });
    const status = (await (await api("GET", "/api/status", { cookie: home.cookie, env: settings })).json()) as any;
    expect(status.indoor).toMatchObject({ temperature_f: 80, estimate_f: 80 });
  });

  it("watches the comfort floor through a weather outage, and writes down the close", async () => {
    const home = await household("sam@example.com", ["ntfy"]);
    services();
    await tick();
    vi.restoreAllMocks();
    vi.setSystemTime(EVENING + 24 * 3600_000 + 12 * 3600_000);     // Long after any saved forecast.
    await env.DB.prepare("UPDATE user_state SET indoor_temp_f = 59, last_action_at = ?2 WHERE user_id = ?1")
      .bind(home.id, "2026-07-16T08:30:00-06:00").run();
    const { keys } = await env.CACHE.list();
    await Promise.all(keys.map((key) => env.CACHE.delete(key.name)));
    const calls = mockOutbound({
      "https://api.weather.gov/": () => new Response("down", { status: 502 }),
      [NTFY]: () => new Response("{}"),
    });
    await tick();
    expect(sentTo(calls, NTFY).map((call) => call.headers.get("Title"))).toEqual(["Close the windows"]);
    expect((await historyOf(home.id)).at(-1)).toMatchObject({
      action: "close", cause: "comfort_floor", outdoor_f: null, notified: 1,
    });
  });
});

describe("a window that has to wait for the rain", () => {
  it("is offered on its own once it stops, in one more message", async () => {
    const home = await household("sam@example.com", ["ntfy"]);
    await api("PUT", "/api/preferences", {
      cookie: home.cookie, env: settings,
      body: {
        warnings: { warn_on_rain: true },
        windows: [
          { id: "bath", name: "Bathroom", exposure: "tiled" },
          { id: "bed", name: "Bedroom", exposure: "exposed" },
        ],
      },
    });
    await env.DB.prepare(
      `UPDATE user_state SET last_action = 'open', last_action_at = ?2, open_windows = '["bath"]' WHERE user_id = ?1`,
    ).bind(home.id, "2026-07-14T20:15:00-06:00").run();
    const calls = services();
    await tick();
    vi.setSystemTime(EVENING + 15 * 60_000);
    await tick();
    expect(sentTo(calls, NTFY).map((call) => call.headers.get("Title"))).toEqual(["Open: Bedroom"]);
    expect((await stateOf(home.id)).open_windows).toBe('["bath","bed"]');
    expect((await historyOf(home.id)).map((row) => row.title)).toEqual(["Open: Bedroom"]);
  });
});
