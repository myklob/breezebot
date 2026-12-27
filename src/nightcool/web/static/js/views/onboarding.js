// First-run setup. Six steps: welcome (or sign-in, on the hosted service),
// address, comfort, the week, notifications, optional warnings. Each step
// saves as it goes, so closing the tab halfway loses nothing.
import { api } from "../api.js";
import { announceScreen, h, mount, toast } from "../dom.js";
import { fmtNum } from "../format.js";
import { icon } from "../icons.js";
import { loadPrefs, save, saver } from "../prefs.js";
import { go, isHosted, loadPresets, onboardingProgress, state } from "../state.js";
import {
  chosenChannels, notificationChannels, presetPicker, scheduleEditor, testButton, warningToggles,
} from "../widgets.js";
import { brandBlock, welcomeArt } from "./signin.js";

// Step 0 is the welcome screen; steps 1–5 are the numbered ones.
const NUMBERED = 5;

function heading(step, title, emphasis, subtitle) {
  return [
    h("div", { class: "eyebrow" }, `Step ${step} of ${NUMBERED}`),
    h("h1", null, title, " ", h("em", null, emphasis)),
    h("p", { class: "subtitle" }, subtitle),
  ];
}

function coords(lat, lon) {
  const ns = lat >= 0 ? "N" : "S";
  const ew = lon >= 0 ? "E" : "W";
  return `${Math.abs(lat).toFixed(4)}° ${ns}, ${Math.abs(lon).toFixed(4)}° ${ew}`;
}

/**
 * The address form, also used by Settings to move house.
 * `onSaved` runs after the new location has been stored.
 */
export function addressForm({ submitLabel, onSaved }) {
  const existing = state.prefs?.location;
  // `found` is the place we will save: {address?, latitude, longitude, timezone?}
  let found = existing && existing.latitude !== null && existing.latitude !== undefined
    ? { address: existing.address, latitude: existing.latitude, longitude: existing.longitude, timezone: existing.timezone }
    : null;
  let foundFor = existing?.address || "";

  const input = h("input", {
    class: "input", type: "text", id: "address", name: "address",
    placeholder: "123 Main St, Denver CO", autocomplete: "street-address",
    value: existing?.address || "", enterkeyhint: "search",
    onInput: () => { if (input.value.trim() !== foundFor) { found = null; paintResult(); } },
  });
  const result = h("div", { "aria-live": "polite" });
  const submit = h("button", { type: "submit", class: "btn btn-primary" }, submitLabel);
  const locate = h("button", { type: "button", class: "btn btn-ghost", style: { marginTop: "10px" } },
    icon("locate", 16), "Use my current location");

  function paintResult(error) {
    if (error) {
      mount(result, h("div", { class: "notice error", style: { marginTop: "12px" } }, icon("alert", 16), h("span", null, error)));
    } else if (found) {
      mount(result, h("div", { class: "map-card" },
        h("div", { class: "map-thumb", "aria-hidden": "true" }),
        h("div", null,
          h("div", { class: "label", style: { marginBottom: "3px" } }, "Found"),
          h("div", { class: "map-addr" },
            found.address || "Your current location",
            h("br"),
            h("span", { class: "muted" }, [coords(found.latitude, found.longitude), found.timezone].filter(Boolean).join(" · ")),
          ),
        ),
      ));
    } else {
      mount(result);
    }
    submit.textContent = found ? submitLabel : "Find this address";
  }

  async function lookup() {
    const address = input.value.trim();
    if (address.length < 3) {
      paintResult("Type your street address, city and state.");
      return;
    }
    const place = await api.lookup(address);
    if (!place.forecast_available) {
      found = null;
      paintResult(`The National Weather Service doesn't have a forecast for that spot, and BreezeBot needs one. It covers the United States. ${place.detail || ""}`.trim());
      return;
    }
    found = { address: place.matched_address, latitude: place.latitude, longitude: place.longitude, timezone: place.timezone };
    foundFor = address;
    paintResult();
  }

  locate.addEventListener("click", () => {
    if (!navigator.geolocation) {
      paintResult("This browser can't share its location. Type the address instead.");
      return;
    }
    locate.disabled = true;
    navigator.geolocation.getCurrentPosition(
      (position) => {
        locate.disabled = false;
        // Four decimals is about ten metres: plenty for a forecast.
        found = {
          address: null,
          latitude: Number(position.coords.latitude.toFixed(4)),
          longitude: Number(position.coords.longitude.toFixed(4)),
        };
        input.value = "";
        foundFor = "";
        paintResult();
      },
      () => {
        locate.disabled = false;
        paintResult("Couldn't get your location. Type the address instead.");
      },
      { enableHighAccuracy: false, timeout: 10000, maximumAge: 600000 },
    );
  });

  const form = h("form", {
    style: { display: "flex", flexDirection: "column", flex: "1" },
    onSubmit: async (event) => {
      event.preventDefault();
      submit.disabled = true;
      try {
        if (!found) {
          await lookup();
          return;
        }
        const location = { latitude: found.latitude, longitude: found.longitude };
        if (found.address) location.address = found.address;
        if (found.timezone) location.timezone = found.timezone;
        await save({ location });
        if (!found.address) {
          // A typed address was checked against the forecast when we looked
          // it up. A shared location wasn't, so check now.
          const status = await api.status();
          const problem = (status.problems || []).find((p) => p.source === "weather");
          if (problem) {
            paintResult(`Saved, but the forecast isn't available there: ${problem.message}`);
            return;
          }
        }
        await onSaved();
      } catch (error) {
        paintResult(error.detail || error.message || "Something went wrong. Please try again.");
      } finally {
        submit.disabled = false;
      }
    },
  },
    h("div", { class: "input-wrap" },
      h("label", { class: "sr-only", for: "address" }, "Street address"),
      h("div", { class: "input-icon" }, icon("pin", 20)),
      input,
    ),
    result,
    locate,
    h("div", { class: "bottom-action" }, submit),
  );
  paintResult();
  return form;
}

export async function renderOnboarding(root, { isCurrent, signOut }) {
  const [prefs, presets] = await Promise.all([loadPrefs(true), loadPresets()]);
  if (!isCurrent()) return;   // They've gone somewhere else meanwhile.
  const first = isHosted() ? 1 : 0;   // Hosted users just came from the sign-in screen.
  let step = Math.min(5, Math.max(first, onboardingProgress.get() ?? first));
  // Never resume past the address step without an address.
  if (step > 1 && !prefs.location) step = 1;

  const stage = h("main", { class: "stage" });
  mount(root, stage);

  // What a step still has to store before it can be left, in either direction.
  // If that fails the person stays on the step, where they can see it.
  let finishStep = null;

  async function show(next) {
    try { await finishStep?.(); } catch { return; }
    step = next;
    onboardingProgress.set(step);
    paint();
    announceScreen(root, "Setup");
    window.scrollTo(0, 0);
  }
  const forward = () => show(step + 1);

  /** For someone already set up who opened this again, perhaps by mistake. */
  function leaveSetup() {
    if (state.session.needs_onboarding) return null;
    return h("button", {
      type: "button", class: "link-btn small",
      onClick: () => { onboardingProgress.clear(); go("#/"); },
    }, "Leave setup");
  }

  function topBar() {
    return h("div", { class: "top-bar" },
      h("button", {
        type: "button", class: `icon-btn ${step <= first ? "invisible" : ""}`, "aria-label": "Back",
        onClick: () => show(step - 1),
      }, icon("back", 16)),
      h("div", {
        class: "progress", role: "progressbar", "aria-label": "Setup progress",
        "aria-valuemin": 0, "aria-valuemax": NUMBERED, "aria-valuenow": Math.max(0, step),
      },
        Array.from({ length: NUMBERED }, (_, i) => h("div", {
          class: `progress-dot ${step > i + 1 ? "done" : step === i + 1 ? "active" : ""}`,
        }))),
      leaveSetup(),
    );
  }

  const steps = {
    0: () => h("div", { class: "step" },
      welcomeArt(),
      brandBlock(),
      h("p", { class: "subtitle" },
        "BreezeBot watches the forecast and tells you when to open the windows to cool the house for free, and when to close them again. Setup takes about two minutes."),
      h("div", { class: "bottom-action" },
        h("button", { type: "button", class: "btn btn-primary", onClick: forward }, "Get started"),
        h("p", { class: "footer-note" }, "This copy runs on your own computer. No account, nothing to sign in to."),
        h("p", { class: "footer-note" }, leaveSetup()),
      ),
    ),

    1: () => h("div", { class: "step" },
      heading(1, "Where do you", "live?",
        "We pull the local forecast for this address from the National Weather Service. It isn't shared with anyone else, and you can change it any time."),
      // A sign-in link belongs to whoever asked for it, and links get
      // forwarded. Say whose account this is before asking where they live.
      isHosted()
        ? h("p", { class: "small muted", style: { marginBottom: "14px" } },
            `You're signed in as ${state.session.user?.email || "someone"}. Not you? `,
            h("button", { type: "button", class: "link-btn", onClick: signOut }, "Sign out"))
        : null,
      addressForm({ submitLabel: "Continue", onSaved: forward }),
    ),

    2: () => {
      let picked = state.prefs.preset && state.prefs.preset !== "custom" ? state.prefs.preset : null;
      if (!picked) picked = state.prefs.location && state.prefs.preset === "custom" ? "custom" : "comfort_first";
      const button = h("button", {
        type: "button", class: "btn btn-primary",
        onClick: async () => {
          button.disabled = true;
          try {
            if (picked !== state.prefs.preset) await save({ preset: picked });
            forward();
          } catch { button.disabled = false; }
        },
      }, "Continue");
      return h("div", { class: "step" },
        heading(2, "How do you like", "it?", "Pick a starting point. You can tune individual days next."),
        presetPicker(presets, picked, (key) => { picked = key; }),
        h("div", { class: "bottom-action" }, button),
      );
    },

    3: () => {
      const changes = saver({ ms: 600, onFailed: () => editor.show(changes.view().schedule) });
      const editor = scheduleEditor(state.prefs.schedule, (patch) => changes.later({ schedule: patch }));
      finishStep = () => changes.flush();
      const button = h("button", {
        type: "button", class: "btn btn-primary",
        onClick: async () => {
          button.disabled = true;
          await forward();
          button.disabled = false;
        },
      }, "Continue");
      return h("div", { class: "step" },
        heading(3, "Your typical", "week",
          "Filled in from your preset. Close the windows on your way out. BreezeBot tells you if it warms up well before that. Tap any day to change it."),
        editor.el,
        h("div", { class: "bottom-action" }, button),
      );
    },

    4: () => {
      const testSlot = h("div", { style: { marginTop: "8px" } });
      const button = h("button", { type: "button", class: "btn btn-primary", onClick: forward }, "Continue");
      const refresh = () => {
        const any = chosenChannels(state.prefs).length > 0;
        mount(testSlot, any ? testButton() : null);
        button.textContent = any ? "Continue" : "Skip for now";
      };
      refresh();
      return h("div", { class: "step" },
        heading(4, "Where should we", "ping you?",
          "You'll get one message when it's time to open the windows and one when it's time to close them."),
        notificationChannels({ compact: true, onChange: refresh }),
        testSlot,
        h("div", { class: "bottom-action" }, button,
          h("p", { class: "footer-note" }, "Without a channel BreezeBot still works; you'd just have to open the app to check.")),
      );
    },

    5: () => {
      const button = h("button", {
        type: "button", class: "btn btn-primary",
        onClick: async () => {
          button.disabled = true;
          try {
            await save({ onboarded: true });
            onboardingProgress.clear();
            state.session = { ...state.session, needs_onboarding: false };
            toast(`All set. Tonight's target is ${fmtNum(todayTarget())}°F.`);
            go("#/");
          } catch { button.disabled = false; }
        },
      }, "Finish setup");
      return h("div", { class: "step" },
        heading(5, "Anything else to", "watch for?",
          "All optional, all off to start. Turn on whatever matters at your house."),
        warningToggles(),
        h("div", { class: "bottom-action" }, button),
      );
    },
  };

  function todayTarget() {
    const keys = ["sun", "mon", "tue", "wed", "thu", "fri", "sat"];
    return state.prefs.schedule[keys[new Date().getDay()]]?.target_f;
  }

  function paint() {
    finishStep = null;
    mount(stage, step === 0 ? null : topBar(), steps[step]());
  }
  paint();
}
