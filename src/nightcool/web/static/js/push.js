// Service worker registration and browser push.
import { api } from "./api.js";

let registration = null;

/** Register the service worker. Called on every load, not only when push is
 *  turned on, so the app shell is cached and updates are picked up. */
export async function registerServiceWorker() {
  if (!("serviceWorker" in navigator)) return null;
  try {
    registration = await navigator.serviceWorker.register("sw.js");
    return registration;
  } catch (error) {
    console.warn("Service worker registration failed:", error);
    return null;
  }
}

const isIos = () =>
  /iPad|iPhone|iPod/.test(navigator.userAgent) ||
  (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);

const isInstalled = () =>
  window.matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;

/**
 * Can this browser receive push right now? If not, `reason` says what the
 * person can do about it, in plain words.
 */
export function pushSupport() {
  if (!window.isSecureContext) {
    return {
      supported: false,
      reason: "Browser notifications need a secure (https) address. On a home network without one, use ntfy instead.",
    };
  }
  if (isIos() && !isInstalled()) {
    return {
      supported: false,
      reason: "On iPhone and iPad, add BreezeBot to your Home Screen first (Share, then Add to Home Screen), open it from there, and turn this on.",
    };
  }
  if (!("serviceWorker" in navigator) || !("PushManager" in window) || !("Notification" in window)) {
    return { supported: false, reason: "This browser doesn't support push notifications." };
  }
  if (Notification.permission === "denied") {
    return {
      supported: false,
      reason: "Notifications are blocked for this site. Allow them in your browser's site settings, then try again.",
    };
  }
  return { supported: true, reason: "" };
}

function keyBytes(base64url) {
  const padded = base64url.replace(/-/g, "+").replace(/_/g, "/").padEnd(Math.ceil(base64url.length / 4) * 4, "=");
  const raw = atob(padded);
  return Uint8Array.from(raw, (c) => c.charCodeAt(0));
}

async function ready() {
  if (!registration) await registerServiceWorker();
  if (!registration) throw new Error("The app couldn't install its background helper in this browser.");
  return navigator.serviceWorker.ready;
}

/** The push subscription this browser already has, if any. */
export async function currentSubscription() {
  if (!("serviceWorker" in navigator) || !("PushManager" in window)) return null;
  try {
    const reg = await navigator.serviceWorker.getRegistration();
    return reg ? await reg.pushManager.getSubscription() : null;
  } catch {
    return null;
  }
}

/**
 * Ask the person to allow notifications. Comes first, before anything is
 * saved: some browsers only show the prompt straight after a tap, and after
 * a "no" there is nothing to switch on.
 */
export async function askToNotify() {
  const support = pushSupport();
  if (!support.supported) throw new Error(support.reason);
  if ((await Notification.requestPermission()) !== "granted") {
    throw new Error("Notifications weren't allowed, so there's nothing to send to this device.");
  }
}

/**
 * Subscribe this browser. The backend must already have web push switched
 * on (that is what creates its signing key).
 */
export async function enablePush() {
  const reg = await ready();
  const { public_key: publicKey } = await api.pushKey();
  const wanted = keyBytes(publicKey);

  // A subscription made for a different server key can't be reused.
  let subscription = await reg.pushManager.getSubscription();
  if (subscription) {
    const existing = new Uint8Array(subscription.options?.applicationServerKey || []);
    const same = existing.length === wanted.length && existing.every((b, i) => b === wanted[i]);
    if (!same) {
      await subscription.unsubscribe();
      subscription = null;
    }
  }
  if (!subscription) {
    subscription = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: wanted });
  }
  await api.pushSubscribe(subscription.toJSON());
  return subscription;
}

/** Stop push on this browser only. */
export async function disablePush() {
  const subscription = await currentSubscription();
  if (!subscription) return;
  await subscription.unsubscribe();
  // Nothing arrives any more, whatever the server says to this. If it misses
  // the news it finds out the next time it tries to send something here.
  await api.pushUnsubscribe(subscription.endpoint).catch((error) => console.warn(error));
}

/**
 * Someone has left the account this browser was signed in to, and whoever
 * uses it next shouldn't get that household's alerts. Only the browser is
 * told: the session that could have told the server is gone.
 */
export async function forgetSubscription() {
  try {
    await (await currentSubscription())?.unsubscribe();
  } catch (error) {
    console.warn("Could not stop this browser's notifications:", error);
  }
}
