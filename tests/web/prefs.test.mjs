// Loading and saving the settings: that changes made close together, on two
// screens, or on two devices don't undo each other.
// Run with: node --test "tests/web/*.test.mjs"
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";

/** What the server has stored. It answers one request at a time, slowly. */
let server;
let requests = [];
let failNext = 0;
let failWith = { status: 503, detail: "Try again later." };
let ask = null;   // If set, what the answer to loading the settings waits for.
let inFlight = 0;
let mostInFlight = 0;

// Just enough of a browser for the modules to load and show a message.
class FakeNode {
  setAttribute() {}
  append() {}
  remove() {}
}
globalThis.Node = FakeNode;
globalThis.window = new EventTarget();
const messages = [];
globalThis.document = Object.assign(new EventTarget(), {
  hidden: false,
  body: new FakeNode(),
  createElement: () => Object.assign(new FakeNode(), {
    append: (child) => { if (typeof child === "string") messages.push(child); },
  }),
});
function setHidden(hidden) {
  document.hidden = hidden;
  document.dispatchEvent(new Event("visibilitychange"));
}
globalThis.fetch = async (path, { method, body, keepalive }) => {
  inFlight += 1;
  mostInFlight = Math.max(mostInFlight, inFlight);
  await new Promise((resolve) => setTimeout(resolve, 5));
  if (method === "GET" && ask) await ask;
  inFlight -= 1;
  const patch = body && JSON.parse(body);
  requests.push({ method, path, patch, keepalive });
  if (method === "PUT") {
    if (failNext > 0) {
      failNext -= 1;
      return Response.json({ detail: failWith.detail }, { status: failWith.status });
    }
    server = mergePatch(server, patch);
  }
  return Response.json(server);
};

const { setUnauthorizedHandler } = await import("../../src/nightcool/web/static/js/api.js");
const { flushSaves, loadPrefs, mergePatch, save, saver } = await import("../../src/nightcool/web/static/js/prefs.js");
const { state } = await import("../../src/nightcool/web/static/js/state.js");

const puts = () => requests.filter((r) => r.method === "PUT").map((r) => r.patch);

beforeEach(async () => {
  server = {
    comfort_floor: { min_indoor_f: 64 },
    prefs: { min_tolerable_outdoor_f: 55, hysteresis_f: 2 },
    gating: { max_dew_point_f: 60, max_aqi: null },
    schedule: { mon: { target_f: 72, leave_at: "07:30", home_all_day: false }, tue: { target_f: 72, leave_at: "07:30", home_all_day: false } },
    notifications: { services: ["ntfy"] },
    windows: [{ id: "kitchen", name: "Kitchen" }],
  };
  failNext = 0;
  failWith = { status: 503, detail: "Try again later." };
  ask = null;
  await loadPrefs(true);
  requests = [];
  messages.length = 0;
  inFlight = 0;
  mostInFlight = 0;
});

test("patches are laid over each other section by section", () => {
  const base = { a: { x: 1, y: 2 }, list: [1, 2], b: null };
  assert.deepEqual(mergePatch(base, { a: { y: 3 }, list: [9], b: { z: 1 } }), { a: { x: 1, y: 3 }, list: [9], b: { z: 1 } });
  assert.deepEqual(mergePatch({ a: { x: 1 } }, { a: { x: null } }), { a: { x: null } });
  assert.deepEqual(base, { a: { x: 1, y: 2 }, list: [1, 2], b: null });
});

test("two settings changed in quick succession are both saved", async () => {
  const changes = saver({ ms: 10 });
  changes.later({ comfort_floor: { min_indoor_f: 65 } });
  changes.later({ prefs: { min_tolerable_outdoor_f: 56 } });
  changes.later({ schedule: { mon: { target_f: 70 } } });
  changes.later({ schedule: { mon: { leave_at: "08:00" }, tue: { target_f: 71 } } });
  // Shown at once, before any of it is stored.
  assert.equal(changes.view().comfort_floor.min_indoor_f, 65);
  assert.equal(changes.view().prefs.hysteresis_f, 2);
  await changes.flush();
  assert.equal(puts().length, 1);
  assert.equal(server.comfort_floor.min_indoor_f, 65);
  assert.equal(server.prefs.min_tolerable_outdoor_f, 56);
  assert.deepEqual(server.schedule.mon, { target_f: 70, leave_at: "08:00", home_all_day: false });
  assert.equal(server.schedule.tue.target_f, 71);
});

test("a switch turned off just after its limit was changed stays off", async () => {
  const changes = saver({ ms: 10 });
  changes.later({ gating: { max_dew_point_f: 61 } });
  await changes.now({ gating: { max_dew_point_f: null } });
  await new Promise((resolve) => setTimeout(resolve, 30));   // Nothing is left to go off late.
  assert.equal(server.gating.max_dew_point_f, null);
  assert.deepEqual(puts(), [{ gating: { max_dew_point_f: null } }]);
});

test("saves go one at a time, in the order they were made", async () => {
  await Promise.all([70, 71, 72, 73].map((target_f) => save({ schedule: { mon: { target_f } } })));
  assert.equal(mostInFlight, 1);
  assert.deepEqual(puts().map((patch) => patch.schedule.mon.target_f), [70, 71, 72, 73]);
  assert.equal(state.prefs.schedule.mon.target_f, 73);
});

test("loading the settings waits for a save that is on its way", async () => {
  save({ schedule: { mon: { target_f: 68 } } });
  assert.equal((await loadPrefs(true)).schedule.mon.target_f, 68);
});

test("a list is changed as it is on the server, not as this page loaded it", async () => {
  // Another device turned on email and added a window since this page loaded.
  server.notifications.services = ["ntfy", "email"];
  server.windows.push({ id: "bedroom", name: "Bedroom" });
  await Promise.all([
    save((prefs) => ({ notifications: { services: [...prefs.notifications.services, "web_push"] } })),
    save((prefs) => ({ notifications: { services: prefs.notifications.services.filter((s) => s !== "ntfy") } })),
    save((prefs) => ({ windows: prefs.windows.map((w) => (w.id === "kitchen" ? { ...w, exposure: "covered" } : w)) })),
  ]);
  assert.deepEqual(server.notifications.services, ["email", "web_push"]);
  assert.deepEqual(server.windows, [{ id: "kitchen", name: "Kitchen", exposure: "covered" }, { id: "bedroom", name: "Bedroom" }]);
});

test("after a failed save the screen goes back to what is stored", async () => {
  const shown = [];
  const changes = saver({ ms: 10, onFailed: () => shown.push(changes.view().schedule) });
  failNext = 1;
  changes.later({ schedule: { mon: { target_f: 60 } } });
  const failed = changes.flush();
  changes.later({ schedule: { tue: { target_f: 65 } } });   // Changed while the first was on its way.
  await assert.rejects(failed, /Try again later/);
  assert.equal(shown.length, 1);
  assert.equal(shown[0].mon.target_f, 72);
  assert.equal(shown[0].tue.target_f, 65);
  // The failure is over: the next save isn't held up by it, and doesn't repeat it.
  await changes.flush();
  await changes.flush();
  assert.equal(server.schedule.mon.target_f, 72);
  assert.equal(server.schedule.tue.target_f, 65);
});

test("leaving a screen or the app sends what is waiting", async () => {
  const changes = saver({ ms: 2_000 });
  changes.later({ comfort_floor: { min_indoor_f: 66 } });
  flushSaves();
  await loadPrefs(true);   // Waits for a save that is on its way, and starts none.
  assert.equal(server.comfort_floor.min_indoor_f, 66);

  changes.later({ comfort_floor: { min_indoor_f: 67 } });
  setHidden(true);
  setHidden(false);
  await loadPrefs(true);
  assert.equal(server.comfort_floor.min_indoor_f, 67);
  // So the browser finishes sending it even if the tab is closing.
  assert.ok(requests.filter((r) => r.method === "PUT").every((r) => r.keepalive));
  flushSaves();   // Nothing left: must not send an empty save.
  await loadPrefs(true);
  assert.equal(puts().length, 2);
});

const addPush = (prefs) => ({ notifications: { services: [...prefs.notifications.services, "web_push"] } });
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

test("closing the tab doesn't lose a change that is still asking for the latest settings", { timeout: 2_000 }, async () => {
  let answer;
  ask = new Promise((resolve) => { answer = resolve; });   // It won't come in time.

  const first = save(addPush);
  await wait(20);
  assert.equal(puts().length, 0);
  window.dispatchEvent(new Event("pagehide"));
  await first;
  assert.deepEqual(server.notifications.services, ["ntfy", "web_push"]);

  // Made while the page was already on its way out.
  await save((prefs) => ({ windows: [...prefs.windows, { id: "bedroom", name: "Bedroom" }] }));
  assert.equal(server.windows.length, 2);
  window.dispatchEvent(new Event("pageshow"));   // Back again, with the Back button.
  answer();
  server.notifications.services = ["email"];
  await save(addPush);
  assert.deepEqual(server.notifications.services, ["email", "web_push"]);
});

test("switching to another app or tab still asks for the latest settings first", async () => {
  server.windows.push({ id: "attic", name: "Attic" });   // Added on another device.
  const changes = save((prefs) => ({ windows: prefs.windows.map((w) => ({ ...w, exposure: "covered" })) }));
  setHidden(true);
  await changes;
  await save(addPush);
  setHidden(false);
  assert.deepEqual(server.windows.map((w) => w.id), ["kitchen", "attic"]);
});

test("a request lost on the way isn't an excuse to use old settings, unless the page is going", { timeout: 5_000 }, async () => {
  const lost = () => Promise.reject(new TypeError("Failed to fetch"));
  server.notifications.services = ["ntfy", "email"];   // Email was added on another device.
  ask = { then: (_, reject) => lost().catch(reject) };
  await assert.rejects(save(addPush));
  assert.equal(puts().length, 0);

  const leaving = save(addPush);
  await wait(50);   // Some browsers drop the request first and say why after.
  window.dispatchEvent(new Event("pagehide"));
  await leaving;
  assert.equal(puts().length, 1);
  window.dispatchEvent(new Event("pageshow"));
});

test("Continue waits for every save, and stops if any of them failed", async () => {
  const changes = saver({ ms: 2_000 });
  failNext = 1;
  changes.later({ schedule: { mon: { target_f: 60 } } });
  flushSaves();                                             // On its way, and it will fail.
  changes.later({ schedule: { tue: { target_f: 65 } } });   // This one won't.
  await assert.rejects(changes.flush(), /Try again later/);
  await loadPrefs(true);
  assert.equal(server.schedule.tue.target_f, 65);
  await changes.flush();   // Nothing on its way any more.
});

test("being signed out during a save is left to the sign-in screen", async () => {
  const redrawn = [];
  const changes = saver({ ms: 10, onSaved: () => redrawn.push("saved"), onFailed: () => redrawn.push(changes.view().schedule) });
  setUnauthorizedHandler(() => { state.prefs = null; });   // As main.js does.

  failNext = 1;
  await assert.rejects(changes.now({ schedule: { mon: { target_f: 60 } } }), /Try again later/);
  assert.deepEqual(messages, ["Try again later."]);
  assert.equal(redrawn.length, 1);

  failNext = 1;
  failWith = { status: 401, detail: "Sign in to continue." };
  await assert.rejects(changes.now({ schedule: { mon: { target_f: 61 } } }), /Sign in to continue/);
  assert.deepEqual(messages, ["Try again later."]);   // No second message on top of that screen,
  assert.equal(redrawn.length, 1);                    // and no redraw from settings that are gone.
  setUnauthorizedHandler(() => {});
});
