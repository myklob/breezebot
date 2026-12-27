// Browser push: which browser gets a household's alerts, and when it stops.
// Run with: node --test "tests/web/*.test.mjs"
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";

let subscribed;
let serverIsDown;
let calls;

const subscription = {
  endpoint: "https://push.example/this-browser",
  unsubscribe: async () => { subscribed = false; return true; },
};
class FakeNode {}
globalThis.Node = FakeNode;
globalThis.window = { PushManager: class {} };
globalThis.document = Object.assign(new EventTarget(), { hidden: false });
Object.defineProperty(globalThis, "navigator", {
  configurable: true,
  value: {
    serviceWorker: {
      getRegistration: async () => ({ pushManager: { getSubscription: async () => (subscribed ? subscription : null) } }),
    },
  },
});
globalThis.fetch = async (path, { body }) => {
  calls.push([path, body && JSON.parse(body)]);
  return serverIsDown ? Response.json({ detail: "Try again later." }, { status: 503 }) : Response.json({ ok: true });
};
console.warn = () => {};

const { disablePush, forgetSubscription } = await import("../../src/nightcool/web/static/js/push.js");
const { chosenChannels } = await import("../../src/nightcool/web/static/js/widgets.js");

beforeEach(() => {
  subscribed = true;
  serverIsDown = false;
  calls = [];
});

test("turning push off stops it in the browser and tells the server", async () => {
  await disablePush();
  assert.equal(subscribed, false);
  assert.deepEqual(calls, [["/api/push/unsubscribe", { endpoint: "https://push.example/this-browser" }]]);
  calls = [];
  await disablePush();   // Already off: nothing to say.
  assert.deepEqual(calls, []);
});

test("if the server can't be told, push stays on rather than half off", async () => {
  serverIsDown = true;
  await assert.rejects(disablePush(), /Try again later/);
  assert.equal(subscribed, true);
});

test("push can be stopped here without the server", async () => {
  await forgetSubscription();
  assert.equal(subscribed, false);
  assert.deepEqual(calls, []);
});

test("a channel counts as chosen only if it reaches someone", () => {
  const chosen = (services, subscriptions) => chosenChannels({ notifications: { services, web_push: { subscriptions } } });
  assert.deepEqual(chosen(["console"], 0), []);
  assert.deepEqual(chosen(["web_push", "ntfy"], 1), ["web_push", "ntfy"]);
  // The last browser signed up has gone: the app mustn't go on saying "On".
  assert.deepEqual(chosen(["web_push"], 0), []);
  assert.deepEqual(chosenChannels({ notifications: { services: ["web_push", "email"] } }), ["email"]);
});
