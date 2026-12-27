// Loading and saving the settings. Every screen saves as you change things,
// so several changes can be on their way at once. Two rules keep them from
// undoing each other:
//
//   - One request at a time, in the order the changes were made.
//   - The server replaces some lists whole (notification channels, windows).
//     A change to one of those is applied to the list as it is now, not as
//     this page loaded it: another device may have changed it since.
import { api } from "./api.js";
import { toast } from "./dom.js";
import { state } from "./state.js";

let last = Promise.resolve();

/** Run `job` once everything asked for before it has finished. */
function inTurn(job) {
  const result = last.then(job);
  last = result.catch(() => {});
  return result;
}

export function loadPrefs(force = false) {
  if (state.prefs && !force) return Promise.resolve(state.prefs);
  return inTurn(async () => {
    state.prefs = await api.preferences();
    return state.prefs;
  });
}

/**
 * Save a change, showing the server's explanation if it refuses. `change` is
 * a partial settings document, or a function that makes one from the settings
 * as they are on the server at that moment. The reply is the whole document.
 */
export async function save(change) {
  try {
    return await inTurn(async () => {
      let patch = change;
      if (typeof change === "function") {
        state.prefs = await api.preferences();
        patch = change(state.prefs);
      }
      state.prefs = await api.savePreferences(patch);
      return state.prefs;
    });
  } catch (error) {
    toast(error.detail || "Couldn't save that.", "error", 5000);
    throw error;
  }
}

const isSection = (value) => typeof value === "object" && value !== null && !Array.isArray(value);

/** `patch` laid over `base`, section by section. Neither is changed. */
export function mergePatch(base, patch) {
  if (!isSection(base) || !isSection(patch)) return patch;
  const merged = { ...base };
  for (const [key, value] of Object.entries(patch)) merged[key] = mergePatch(base[key], value);
  return merged;
}

const waiting = new Set();   // Debounced calls that haven't run yet.

/** Run `fn` after the person stops changing things for a moment. */
export function debounce(fn, ms = 450) {
  let timer = null;
  const run = () => {
    clearTimeout(timer);
    waiting.delete(run);
    return fn();
  };
  const wrapped = () => {
    clearTimeout(timer);
    timer = setTimeout(run, ms);
    waiting.add(run);
  };
  wrapped.flush = () => (waiting.has(run) ? run() : undefined);
  return wrapped;
}

/** Don't wait any longer: the person is leaving this screen, or the app. */
export function flushSaves() {
  for (const run of [...waiting]) run();
}
if (typeof document !== "undefined") {
  document.addEventListener("visibilitychange", () => { if (document.hidden) flushSaves(); });
}

/**
 * Collects a screen's changes for a moment and sends them together, so two
 * settings changed in quick succession both arrive.
 *
 * If a save fails, `onFailed` should redraw the controls from `view()`, or
 * the screen goes on showing a value that was never stored.
 */
export function saver({ ms = 450, onSaved = () => {}, onFailed = () => {} } = {}) {
  let pending = null;
  let sending = null;        // The latest save still on its way, if any.
  const onTheirWay = [];

  function send() {
    const patch = pending;
    pending = null;
    onTheirWay.push(patch);
    const landed = () => { onTheirWay.splice(onTheirWay.indexOf(patch), 1); };
    const mine = save(patch).then(
      () => { landed(); onSaved(); },
      (error) => { landed(); onFailed(); throw error; },
    );
    sending = mine;
    const done = () => { if (sending === mine) sending = null; };
    mine.then(done, done);
  }
  const later = debounce(send, ms);

  return {
    /** Save this soon, along with anything else changed meanwhile. */
    later(patch) {
      pending = mergePatch(pending, patch);
      later();
    },
    /** Save this and anything waiting at once. Rejects if it fails. */
    now(patch) {
      pending = mergePatch(pending, patch);
      later();
      return this.flush();
    },
    /** Send what is waiting. Resolves once it is stored, rejects if it isn't. */
    flush() {
      later.flush();
      return sending ?? Promise.resolve();
    },
    /** The settings as this screen should show them: stored, plus unsaved changes. */
    view: () => [...onTheirWay, pending ?? {}].reduce(mergePatch, state.prefs),
  };
}
