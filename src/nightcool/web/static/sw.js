// BreezeBot service worker: keeps the app shell available offline and shows
// push notifications.
//
// The shell is fetched network-first. An earlier version served it from the
// cache forever, which meant an installed app never picked up an update;
// now the cache is only a fallback for when the network is down. The browser
// has a cache of its own that answers before the network does, so each request
// here also tells it to check with the server.

const CACHE = "breezebot-shell-v4";

const SHELL = [
  "./",
  "config.js",
  "manifest.webmanifest",
  "css/theme.css",
  "css/app.css",
  "js/main.js",
  "js/api.js",
  "js/chart.js",
  "js/dom.js",
  "js/format.js",
  "js/gates.js",
  "js/icons.js",
  "js/prefs.js",
  "js/push.js",
  "js/state.js",
  "js/widgets.js",
  "js/views/dashboard.js",
  "js/views/history.js",
  "js/views/onboarding.js",
  "js/views/settings.js",
  "js/views/signin.js",
  "fonts/fraunces.woff2",
  "fonts/fraunces-italic.woff2",
  "fonts/geist.woff2",
  "fonts/geist-mono.woff2",
  "icons/icon-192.png",
];

self.addEventListener("install", (event) => {
  event.waitUntil((async () => {
    const cache = await caches.open(CACHE);
    // Best effort: one missing file shouldn't stop the worker installing.
    await Promise.all(SHELL.map((path) => cache.add(new Request(path, { cache: "reload" })).catch(() => {})));
    await self.skipWaiting();
  })());
});

self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    const names = await caches.keys();
    await Promise.all(names.filter((name) => name !== CACHE).map((name) => caches.delete(name)));
    await self.clients.claim();
  })());
});

const isApi = (url) =>
  url.pathname.startsWith("/api/") || url.pathname.startsWith("/auth/") || url.pathname === "/healthz";

// Fonts and icons never change under the same name.
const isImmutable = (url) => /\/(fonts|icons)\//.test(url.pathname);

async function networkFirst(request) {
  const cache = await caches.open(CACHE);
  try {
    const response = await fetch(request, { cache: "no-cache" });
    // A page is stored without its query: an emailed sign-in link has its
    // token there, and that has no business staying on the device.
    const key = request.mode === "navigate" ? request.url.replace(/[?#].*$/, "") : request;
    if (response.ok) cache.put(key, response.clone());
    return response;
  } catch (error) {
    const cached = await cache.match(request, { ignoreSearch: request.mode === "navigate" });
    if (cached) return cached;
    if (request.mode === "navigate") {
      const shell = await cache.match("./");
      if (shell) return shell;
    }
    throw error;
  }
}

async function cacheFirst(request) {
  const cache = await caches.open(CACHE);
  const cached = await cache.match(request);
  if (cached) return cached;
  const response = await fetch(request);
  if (response.ok) cache.put(request, response.clone());
  return response;
}

self.addEventListener("fetch", (event) => {
  const { request } = event;
  if (request.method !== "GET") return;
  const url = new URL(request.url);
  // Live data is never cached: a stale "open the windows" is worse than none.
  if (url.origin !== self.location.origin || isApi(url)) return;
  event.respondWith(isImmutable(url) ? cacheFirst(request) : networkFirst(request));
});

self.addEventListener("push", (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch {
    data = { title: "BreezeBot", body: event.data ? event.data.text() : "" };
  }
  event.waitUntil(self.registration.showNotification(data.title || "BreezeBot", {
    body: data.body || "",
    // One notification at a time: a newer message replaces the older one.
    tag: data.tag || "breezebot",
    renotify: true,
    icon: "icons/icon-192.png",
    badge: "icons/badge-96.png",
    data: { url: data.url || "./" },
  }));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const target = new URL(event.notification.data?.url || "./", self.registration.scope).href;
  event.waitUntil((async () => {
    const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const client of windows) {
      if (client.url.startsWith(self.registration.scope) && "focus" in client) return client.focus();
    }
    return self.clients.openWindow(target);
  })());
});
