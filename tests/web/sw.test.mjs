// The service worker, run in a stand-in for the browser's worker scope.
// Run with: node --test "tests/web/*.test.mjs"
import assert from "node:assert/strict";
import { existsSync, readFileSync, readdirSync, statSync } from "node:fs";
import { dirname, join, relative, resolve } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const STATIC = resolve(dirname(fileURLToPath(import.meta.url)), "../../src/nightcool/web/static");
const ORIGIN = "https://app.example";
const SCOPE = ORIGIN + "/";

/** Load sw.js into a fake worker scope and hand back the pieces to poke at. */
function loadWorker({ network = async () => new Response("fresh") } = {}) {
  const listeners = {};
  const store = new Map();          // request URL -> Response
  const shown = [];
  const opened = [];
  const windows = [];
  const asked = [];                 // {url, cache} of every request that left the worker
  // A request made inside the worker, where addresses are relative to it.
  class WorkerRequest {
    constructor(path, init = {}) { this.url = new URL(path, SCOPE).href; this.cache = init.cache; }
  }
  const cache = {
    add: async (request) => {
      asked.push({ url: request.url, cache: request.cache });
      store.set(request.url, new Response("precached"));
    },
    put: async (request, response) => { store.set(request.url ?? new URL(request, SCOPE).href, response); },
    match: async (request) => store.get(typeof request === "string" ? new URL(request, SCOPE).href : request.url),
  };
  const deleted = [];
  const scope = {
    URL, Response, Promise, console, Request: WorkerRequest,
    fetch: (request, init = {}) => {
      asked.push({ url: request.url, cache: init.cache });
      return network(request);
    },
    caches: {
      open: async () => cache,
      keys: async () => ["breezebot-shell-v1", "breezebot-shell-v3", "breezebot-shell-v4"],
      delete: async (name) => { deleted.push(name); },
    },
    self: {
      location: new URL(SCOPE),
      addEventListener: (type, fn) => { listeners[type] = fn; },
      skipWaiting: async () => {},
      clients: {
        claim: async () => {},
        matchAll: async () => windows,
        openWindow: async (url) => { opened.push(url); },
      },
      registration: {
        scope: SCOPE,
        // Copied through JSON: objects made inside the worker's scope belong
        // to another realm and would never compare equal to ours.
        showNotification: async (title, options) => { shown.push(JSON.parse(JSON.stringify({ title, ...options }))); },
      },
    },
  };
  vm.runInNewContext(readFileSync(join(STATIC, "sw.js"), "utf8"), scope);

  /** Fire an event and wait for whatever it asked the browser to wait for. */
  async function fire(type, event = {}) {
    let waited;
    let responded;
    listeners[type]({ ...event, waitUntil: (p) => { waited = p; }, respondWith: (p) => { responded = p; } });
    await waited;
    return responded;
  }
  return { fire, store, shown, opened, windows, deleted, asked };
}

const get = (path, mode = "cors") => ({ method: "GET", url: new URL(path, SCOPE).href, mode });

function filesUnder(dir) {
  return readdirSync(dir).flatMap((name) => {
    const full = join(dir, name);
    return statSync(full).isDirectory() ? filesUnder(full) : [relative(STATIC, full).replaceAll("\\", "/")];
  });
}

test("everything the app needs offline is precached, and everything precached exists", async () => {
  const worker = loadWorker();
  await worker.fire("install");
  const precached = [...worker.store.keys()].map((url) => url.slice(SCOPE.length));

  for (const path of precached) {
    if (path === "") continue;   // "./" is index.html
    assert.ok(existsSync(join(STATIC, path)), `${path} is precached but is not a file`);
  }
  // Every script and stylesheet the app is made of has to be on the list, or
  // the app breaks offline the first time someone adds a module.
  const needed = filesUnder(STATIC).filter((path) => /^(js|css)\//.test(path));
  for (const path of needed) {
    assert.ok(precached.includes(path), `${path} is missing from the service worker's SHELL list`);
  }
  assert.ok(precached.includes(""));
  assert.ok(precached.includes("config.js"));
});

test("activation clears caches from earlier versions only", async () => {
  const worker = loadWorker();
  await worker.fire("activate");
  assert.deepEqual(worker.deleted, ["breezebot-shell-v1", "breezebot-shell-v3"]);
});

test("live data is never served by the worker", async () => {
  const worker = loadWorker();
  for (const path of ["/api/status", "/api/preferences", "/auth/logout", "/healthz"]) {
    assert.equal(await worker.fire("fetch", { request: get(path) }), undefined, path);
  }
  // Nor anything on another origin (the API, when it is hosted separately).
  assert.equal(await worker.fire("fetch", { request: { method: "GET", url: "https://api.example/api/status" } }), undefined);
  // Nor anything that changes state.
  assert.equal(await worker.fire("fetch", { request: { ...get("/js/main.js"), method: "POST" } }), undefined);
});

test("the app shell comes from the network, so updates arrive", async () => {
  const worker = loadWorker({ network: async () => new Response("new version") });
  await worker.fire("install");
  const response = await worker.fire("fetch", { request: get("/js/main.js") });
  assert.equal(await response.text(), "new version");
  // And the fresh copy replaces the cached one for next time offline.
  assert.equal(await worker.store.get(SCOPE + "js/main.js").clone().text(), "new version");
});

test("the browser's own cache is never trusted to answer for the server", async () => {
  // Without this, browsers go on using an old script for days after an upgrade.
  const worker = loadWorker();
  await worker.fire("install");
  assert.ok(worker.asked.length > 10);
  assert.deepEqual([...new Set(worker.asked.map((request) => request.cache))], ["reload"]);
  worker.asked.length = 0;
  await worker.fire("fetch", { request: get("/js/main.js") });
  await worker.fire("fetch", { request: get("/", "navigate") });
  assert.deepEqual(worker.asked.map((request) => request.cache), ["no-cache", "no-cache"]);
});

test("a sign-in link's token isn't kept with the page", async () => {
  const worker = loadWorker();
  await worker.fire("fetch", { request: get("/?magic_token=secret", "navigate") });
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.deepEqual([...worker.store.keys()], [SCOPE]);
});

test("offline, the shell falls back to the cache", async () => {
  const worker = loadWorker({ network: async () => { throw new TypeError("offline"); } });
  await worker.fire("install");
  const script = await worker.fire("fetch", { request: get("/js/main.js") });
  assert.equal(await script.text(), "precached");
  // Any page address gets the app shell.
  const page = await worker.fire("fetch", { request: get("/some/deep/link", "navigate") });
  assert.equal(await page.text(), "precached");
  // Something that was never cached fails like any offline request.
  await assert.rejects(worker.fire("fetch", { request: get("/not-cached.js") }), /offline/);
});

test("an error page from the server is not cached over a good copy", async () => {
  const worker = loadWorker({ network: async () => new Response("bad gateway", { status: 502 }) });
  await worker.fire("install");
  const response = await worker.fire("fetch", { request: get("/js/main.js") });
  assert.equal(response.status, 502);
  assert.equal(await worker.store.get(SCOPE + "js/main.js").text(), "precached");
});

test("fonts and icons are served from the cache without asking the network", async () => {
  let asked = 0;
  const worker = loadWorker({ network: async () => { asked += 1; return new Response("from network"); } });
  await worker.fire("install");
  const font = await worker.fire("fetch", { request: get("/fonts/geist.woff2") });
  assert.equal(await font.text(), "precached");
  assert.equal(asked, 0);
  // An icon that wasn't precached is fetched once and then kept.
  await worker.fire("fetch", { request: get("/icons/icon-512.png") });
  await worker.fire("fetch", { request: get("/icons/icon-512.png") });
  assert.equal(asked, 1);
});

const push = (payload) => ({ data: payload === undefined ? null : { json: () => JSON.parse(payload), text: () => payload } });

test("a push message becomes a notification", async () => {
  const worker = loadWorker();
  await worker.fire("push", push(JSON.stringify({ title: "Open the windows", body: "Outdoor 61°F, indoor 76°F.", tag: "breezebot", url: "/#/history" })));
  assert.deepEqual(worker.shown, [{
    title: "Open the windows",
    body: "Outdoor 61°F, indoor 76°F.",
    tag: "breezebot",
    renotify: true,
    icon: "icons/icon-192.png",
    badge: "icons/badge-96.png",
    data: { url: "/#/history" },
  }]);
  // The files it points at exist.
  assert.ok(existsSync(join(STATIC, "icons/icon-192.png")));
  assert.ok(existsSync(join(STATIC, "icons/badge-96.png")));
});

test("a push with only a title and body gets the defaults", async () => {
  const worker = loadWorker();
  await worker.fire("push", push(JSON.stringify({ title: "Close the windows", body: "It's warming up." })));
  assert.equal(worker.shown[0].tag, "breezebot");
  assert.deepEqual(worker.shown[0].data, { url: "./" });
});

test("a push that isn't JSON, or is empty, still shows something", async () => {
  const worker = loadWorker();
  await worker.fire("push", push("Close the windows"));
  await worker.fire("push", push(undefined));
  assert.deepEqual(worker.shown.map((n) => [n.title, n.body]), [["BreezeBot", "Close the windows"], ["BreezeBot", ""]]);
});

test("tapping a notification focuses the open app, or opens it", async () => {
  const worker = loadWorker();
  let closed = 0;
  const notification = { close: () => { closed += 1; }, data: { url: "/#/history" } };

  await worker.fire("notificationclick", { notification });
  assert.deepEqual(worker.opened, [ORIGIN + "/#/history"]);

  let focused = 0;
  worker.windows.push({ url: ORIGIN + "/#/settings", focus: async () => { focused += 1; } });
  await worker.fire("notificationclick", { notification });
  assert.equal(focused, 1);
  assert.equal(worker.opened.length, 1);
  assert.equal(closed, 2);
});
