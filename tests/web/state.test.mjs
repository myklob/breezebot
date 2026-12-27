// What the app remembers on this device.
// Run with: node --test "tests/web/*.test.mjs"
import assert from "node:assert/strict";
import { mock, test } from "node:test";

const stored = new Map();
globalThis.window = {};
globalThis.localStorage = {
  getItem: (key) => stored.get(key) ?? null,
  setItem: (key, value) => stored.set(key, value),
  removeItem: (key) => stored.delete(key),
};
const { onboardingProgress, pendingLink } = await import("../../src/nightcool/web/static/js/state.js");

test("a sign-in method waiting to be connected is forgotten when the server forgets it", () => {
  mock.timers.enable({ apis: ["Date"], now: 1_000_000 });
  assert.equal(pendingLink.get(), null);
  pendingLink.set({ token: "tok", method: "google" });
  mock.timers.setTime(1_000_000 + 14 * 60_000);
  assert.equal(pendingLink.get().token, "tok");
  assert.equal(pendingLink.get().method, "google");
  mock.timers.setTime(1_000_000 + 15 * 60_000);
  assert.equal(pendingLink.get(), null);
  // A device whose clock was set back can't tell how old it is.
  mock.timers.setTime(500_000);
  assert.equal(pendingLink.get(), null);
  mock.timers.setTime(1_000_000);
  pendingLink.clear();
  assert.equal(pendingLink.get(), null);
  mock.timers.reset();
});

test("something else under the same name is ignored", () => {
  for (const junk of ["not json", "null", "7", '{"token":"old, without a date"}']) {
    stored.set("breezebot.pending-link", junk);
    assert.equal(pendingLink.get(), null);
  }
});

test("the setup step survives a reload, and step 0 counts", () => {
  assert.equal(onboardingProgress.get(), null);
  onboardingProgress.set(0);
  assert.equal(onboardingProgress.get(), 0);
  onboardingProgress.clear();
  assert.equal(onboardingProgress.get(), null);
});
