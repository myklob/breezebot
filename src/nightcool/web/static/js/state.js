// What the app knows right now, shared between screens.
import { api } from "./api.js";

export const state = {
  session: null,   // GET /api/session
  prefs: null,     // GET /api/preferences
  presets: null,   // GET /api/presets
};

export const isHosted = () => state.session?.mode === "hosted";

export async function loadPrefs(force = false) {
  if (!state.prefs || force) state.prefs = await api.preferences();
  return state.prefs;
}

/** Save a partial settings document; the reply is the whole new document. */
export async function savePrefs(patch) {
  state.prefs = await api.savePreferences(patch);
  return state.prefs;
}

export async function loadPresets() {
  if (!state.presets) state.presets = (await api.presets()).presets;
  return state.presets;
}

/** Go to a screen. Re-entering the current one re-renders it. */
export function go(hash) {
  if (location.hash === hash) window.dispatchEvent(new HashChangeEvent("hashchange"));
  else location.hash = hash;
}

// Small things worth remembering on this device. Storage can be unavailable
// (private windows, blocked site data), so every access is guarded and the
// app works without it.
function read(key) {
  try { return localStorage.getItem(key); } catch { return null; }
}
function write(key, value) {
  try {
    if (value === null) localStorage.removeItem(key);
    else localStorage.setItem(key, value);
  } catch { /* fine */ }
}

const ONBOARDING_KEY = "breezebot.onboarding-step";
const INSTALL_KEY = "breezebot.install-hint-dismissed";
const LINK_KEY = "breezebot.pending-link";

/** Which onboarding step someone was on, so a reload resumes there. */
export const onboardingProgress = {
  get() {
    const raw = read(ONBOARDING_KEY);
    const step = raw === null ? NaN : Number(raw);
    return Number.isInteger(step) ? step : null;
  },
  set(step) { write(ONBOARDING_KEY, String(step)); },
  clear() { write(ONBOARDING_KEY, null); },
};

export const installHint = {
  dismissed: () => read(INSTALL_KEY) === "1",
  dismiss: () => write(INSTALL_KEY, "1"),
};

/** A sign-in method waiting to be attached to an existing account. Kept for
 *  this tab only; the token itself expires after 15 minutes. */
export const pendingLink = {
  get() {
    try { return JSON.parse(sessionStorage.getItem(LINK_KEY) || "null"); } catch { return null; }
  },
  set(value) {
    try { sessionStorage.setItem(LINK_KEY, JSON.stringify(value)); } catch { /* fine */ }
  },
  clear() {
    try { sessionStorage.removeItem(LINK_KEY); } catch { /* fine */ }
  },
};
