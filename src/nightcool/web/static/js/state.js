// What the app knows right now, shared between screens.
import { api } from "./api.js";

export const state = {
  session: null,   // GET /api/session
  prefs: null,     // GET /api/preferences; loaded and saved by prefs.js
  presets: null,   // GET /api/presets
};

export const isHosted = () => state.session?.mode === "hosted";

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
const ACCOUNT_KEY = "breezebot.account";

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

/** The id of the account last signed in to here, to notice when it changes. */
export const lastAccount = {
  get: () => read(ACCOUNT_KEY),
  set: (id) => write(ACCOUNT_KEY, id),
};

export const installHint = {
  dismissed: () => read(INSTALL_KEY) === "1",
  dismiss: () => write(INSTALL_KEY, "1"),
};

// How long the server keeps a link token.
const LINK_LIFETIME_MS = 15 * 60 * 1000;

/** A sign-in method waiting to be attached to an existing account. Shared by
 *  all tabs, because an emailed sign-in link opens in a new one. The token is
 *  no use to anyone else: the server takes it only from its own account. */
export const pendingLink = {
  get() {
    let saved = null;
    try { saved = JSON.parse(read(LINK_KEY) || "null"); } catch { /* not ours */ }
    const age = Date.now() - saved?.savedAt;
    return age >= 0 && age < LINK_LIFETIME_MS ? saved : null;
  },
  set({ token, method }) { write(LINK_KEY, JSON.stringify({ token, method, savedAt: Date.now() })); },
  clear() { write(LINK_KEY, null); },
};
