// Settings: a menu, and one page per topic. Everything saves as you change it.
import { api } from "../api.js";
import { confirmDialog, h, mount, stepper, toast, toggle } from "../dom.js";
import { ago, fmtNum } from "../format.js";
import { icon } from "../icons.js";
import { go, isHosted, loadPresets, loadPrefs, onboardingProgress, state } from "../state.js";
import {
  chosenChannels, debounce, notificationChannels, presetPicker, save, scheduleEditor, testButton, warningToggles,
} from "../widgets.js";
import { addressForm } from "./onboarding.js";

const METHOD_NAMES = { google: "Google", apple: "Apple", magic_link: "Emailed link" };

function page(root, title, backHref, ...content) {
  mount(root, h("main", { class: "shell" },
    h("header", { class: "app-header" },
      h("a", { class: "icon-btn", href: backHref, "aria-label": "Back" }, icon("back", 16)),
      h("div", { class: "grow" }, h("h1", null, title)),
    ),
    content,
  ));
}

function line(name, desc, control) {
  return h("div", { class: "setting-line" },
    h("div", { class: "text" },
      h("div", { class: "name" }, name),
      desc ? h("div", { class: "desc" }, desc) : null),
    control,
  );
}

// ---- Menu --------------------------------------------------------------------

function menu(root) {
  const prefs = state.prefs;
  const channels = chosenChannels(prefs);
  const warningsOn = [
    prefs.warnings.warn_on_rain, prefs.warnings.warn_on_gusts, prefs.warnings.bad_wind_sector_deg !== null,
    prefs.gating.max_dew_point_f !== null, prefs.gating.max_aqi !== null,
  ].filter(Boolean).length;
  const presetName = (state.presets || []).find((p) => p.key === prefs.preset)?.name || "Custom";

  const item = (href, iconName, title, desc) => h("a", { class: "menu-item", href },
    h("div", { class: "toggle-icon" }, icon(iconName)),
    h("div", { class: "toggle-text" },
      h("div", { class: "toggle-title" }, title),
      h("div", { class: "toggle-desc" }, desc)),
    h("span", { class: "chev" }, icon("chevron", 16)),
  );

  page(root, "Settings", "#/",
    prefs.can_save === false
      ? h("div", { class: "notice warn" }, icon("alert", 16),
          h("span", null, "BreezeBot was started without a config file it can write to, so changes here last only until it restarts."))
      : null,
    h("nav", { class: "menu", "aria-label": "Settings" },
      item("#/settings/home", "home", "Home", prefs.location?.address || "Where the house is, and how warm it is inside"),
      item("#/settings/comfort", "thermometer", "Comfort", presetName),
      item("#/settings/schedule", "calendar", "Weekly schedule", "Targets and when you leave, day by day"),
      item("#/settings/notifications", "bell", "Notifications",
        channels.length ? `On: ${channels.map((c) => ({ web_push: "browser", ntfy: "ntfy", pushover: "Pushover", email: "email" }[c] || c)).join(", ")}` : "Off"),
      item("#/settings/warnings", "alert", "Warnings",
        warningsOn ? `${warningsOn} of 5 on` : "Rain, wind, humid air, air quality. All off"),
      item("#/settings/windows", "window", "Windows",
        `${prefs.windows.length} ${prefs.windows.length === 1 ? "window" : "windows"}`),
      item("#/settings/account", "user", isHosted() ? "Account" : "About", isHosted() ? state.session.user?.email || "" : `Version ${state.session.version}`),
    ),
  );
}

// ---- Home ---------------------------------------------------------------------

function homePage(root) {
  const prefs = state.prefs;
  const indoor = prefs.indoor;
  let indoorCard;
  if (indoor.source === "manual") {
    const saveIndoor = debounce(async (value) => {
      try {
        await api.setIndoor(value);
        await loadPrefs(true);
        toast("Indoor temperature updated.");
      } catch (error) {
        toast(error.detail || "Couldn't save that.", "error");
      }
    }, 700);
    indoorCard = h("section", { class: "card" },
      line("Indoor temperature",
        indoor.updated_at
          ? `You set this ${ago(indoor.updated_at)}. BreezeBot can't measure it, so update it when it changes.`
          : "What your thermostat says. BreezeBot can't measure it, so it's using a guess until you set it.",
        stepper(indoor.temperature_f ?? indoor.default_f ?? 72, { min: 40, max: 100, step: 0.5, label: "indoor temperature" }, saveIndoor)),
    );
  } else {
    indoorCard = h("section", { class: "card" },
      line("Indoor temperature", `Read automatically (${indoor.source.replace(/_/g, " ")}). Change the source in the config file.`,
        h("span", { class: "day-temp" }, fmtNum(indoor.temperature_f, 1), h("span", { class: "deg" }, "°F"))));
  }

  page(root, "Home", "#/settings",
    h("h2", { class: "section-title" }, "Address"),
    h("p", { class: "subtitle" }, "The forecast comes from the National Weather Service for this spot."),
    h("div", { style: { display: "flex", flexDirection: "column" } },
      addressForm({
        submitLabel: "Save address",
        onSaved: async () => { toast("Address saved."); },
      })),
    h("h2", { class: "section-title" }, "Inside"),
    indoorCard,
  );
}

// ---- Comfort ------------------------------------------------------------------

async function comfortPage(root) {
  const presets = await loadPresets();
  const pickerSlot = h("div", null);
  const numbersSlot = h("div", null);

  const later = debounce(async (patch) => {
    try {
      await save(patch);
      // Hand-tuned numbers may no longer match the preset they started from.
      paintPicker();
    } catch { /* already reported */ }
  });

  function paintPicker() {
    mount(pickerSlot, presetPicker(presets, state.prefs.preset, async (key) => {
      try {
        await save({ preset: key });
        if (key !== "custom") toast(`Switched to ${presets.find((p) => p.key === key).name}. Your week now uses its numbers.`);
        paintNumbers();
      } catch { paintPicker(); }
    }));
  }

  function paintNumbers() {
    const p = state.prefs;
    mount(numbersSlot, h("section", { class: "card" },
      line("Never cool the house below", "If it gets this cool inside, BreezeBot says to close up.",
        stepper(p.comfort_floor.min_indoor_f, { min: 50, max: 80, label: "comfort floor" },
          (value) => later({ comfort_floor: { min_indoor_f: value } }))),
      line("Don't let in air colder than", "Below this, outside air is too cold to be pleasant.",
        stepper(p.prefs.min_tolerable_outdoor_f, { min: 30, max: 70, label: "coldest outdoor air" },
          (value) => later({ prefs: { min_tolerable_outdoor_f: value } }))),
      line("Outside must be cooler by", "How much cooler than inside before it's worth opening. Stops back-and-forth alerts.",
        stepper(p.prefs.hysteresis_f, { min: 0, max: 10, step: 0.5, unit: "°", label: "minimum difference" },
          (value) => later({ prefs: { hysteresis_f: value } }))),
    ));
  }

  paintPicker();
  paintNumbers();
  page(root, "Comfort", "#/settings",
    h("p", { class: "subtitle" }, "A preset sets your nightly target and the limits below. Per-day targets are under Weekly schedule."),
    pickerSlot,
    h("h2", { class: "section-title" }, "Fine tuning"),
    numbersSlot,
  );
  return () => later.flush();
}

// ---- Schedule -----------------------------------------------------------------

function schedulePage(root) {
  let pending = {};
  const later = debounce(async () => {
    const patch = pending;
    pending = {};
    try { await save({ schedule: patch }); } catch { /* already reported */ }
  }, 600);
  page(root, "Weekly schedule", "#/settings",
    h("p", { class: "subtitle" }, "How cool you want the house by morning, and when you head out. BreezeBot tells you to close the windows before you leave."),
    scheduleEditor(state.prefs.schedule, (patch) => {
      for (const [day, change] of Object.entries(patch)) pending[day] = { ...pending[day], ...change };
      later();
    }),
  );
  return () => later.flush();
}

// ---- Notifications ------------------------------------------------------------

function notificationsPage(root) {
  const p = state.prefs.prefs;
  const quiet = { start: p.quiet_hours_start, end: p.quiet_hours_end };
  const saveQuiet = debounce(() => {
    save({ prefs: { quiet_hours_start: quiet.start, quiet_hours_end: quiet.end } }).catch(() => {});
  });
  const timeInput = (key, label) => h("input", {
    type: "time", class: "input input-small", value: quiet[key], "aria-label": label,
    onChange: (e) => { if (e.target.value) { quiet[key] = e.target.value; saveQuiet(); } },
  });

  page(root, "Notifications", "#/settings",
    h("p", { class: "subtitle" }, "One message when it's time to open the windows, one when it's time to close them."),
    notificationChannels(),
    h("div", { style: { margin: "10px 0 0" } }, testButton()),
    h("h2", { class: "section-title" }, "Quiet hours"),
    h("section", { class: "card" },
      line("Don't suggest opening between", "You won't be told to open the windows during these hours. Alerts to close them still come through.",
        h("span", { style: { display: "inline-flex", alignItems: "center", gap: "6px" } },
          timeInput("start", "Quiet hours start"), h("span", { class: "muted" }, "and"), timeInput("end", "Quiet hours end")))),
  );
  return () => saveQuiet.flush();
}

// ---- Warnings -----------------------------------------------------------------

function warningsPage(root) {
  page(root, "Warnings", "#/settings",
    h("p", { class: "subtitle" }, "Extra things to check before letting the outside in. All optional; turn on what matters at your house."),
    warningToggles(state.prefs),
  );
}

// ---- Windows ------------------------------------------------------------------

const EXPOSURES = [["exposed", "Open to rain"], ["covered", "Sheltered"], ["tiled", "Rain is fine"]];
const SECURITIES = [["secure", "Nothing loose"], ["unsecure", "Loose things nearby"]];

function slug(name, taken) {
  const base = name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "") || "window";
  let id = base;
  for (let n = 2; taken.has(id); n++) id = `${base}-${n}`;
  return id;
}

function segmented(options, value, label, onChange) {
  const buttons = options.map(([key, text]) => h("button", {
    type: "button", "aria-pressed": key === value ? "true" : "false",
    onClick: () => {
      buttons.forEach((b) => b.setAttribute("aria-pressed", b === button(key) ? "true" : "false"));
      onChange(key);
    },
  }, text));
  const button = (key) => buttons[options.findIndex(([k]) => k === key)];
  return h("div", { class: "seg", role: "group", "aria-label": label }, buttons);
}

function windowsPage(root) {
  let windows = structuredClone(state.prefs.windows);
  const list = h("div", null);
  const later = debounce(async () => {
    try { await save({ windows }); } catch { /* already reported */ }
  }, 600);
  const sectorSet = state.prefs.warnings.bad_wind_sector_deg !== null;

  function card(win, index) {
    return h("section", { class: "card window-card" },
      h("div", { class: "head" },
        h("input", {
          class: "input", value: win.name, "aria-label": "Window name", maxlength: 60,
          onChange: (e) => {
            const name = e.target.value.trim();
            if (!name) { e.target.value = win.name; return; }
            win.name = name;
            later();
          },
        }),
        h("button", {
          type: "button", class: "icon-btn", "aria-label": `Remove ${win.name}`, disabled: windows.length === 1,
          onClick: () => { windows.splice(index, 1); paint(); later(); },
        }, icon("trash", 16)),
      ),
      h("div", null,
        h("div", { class: "field-label" }, "If it rains"),
        segmented(EXPOSURES, win.exposure, "Rain exposure", (key) => { win.exposure = key; later(); })),
      h("div", null,
        h("div", { class: "field-label" }, "If it's gusty"),
        segmented(SECURITIES, win.security, "Gust safety", (key) => { win.security = key; later(); })),
      sectorSet
        ? h("div", { class: "setting-line" },
            h("div", { class: "text" },
              h("div", { class: "name" }, "Faces the bad wind direction"),
              h("div", { class: "desc" }, "Mark only the windows that face it, and the others can still open when the wind is wrong.")),
            toggle(win.on_bad_wind_sector, (on) => { win.on_bad_wind_sector = on; later(); }, `${win.name} faces the bad wind direction`))
        : null,
    );
  }

  function paint() {
    mount(list, windows.map(card));
  }
  paint();

  page(root, "Windows", "#/settings",
    h("p", { class: "subtitle" }, "One entry is enough. Add more if some windows can stay open in rain or wind when others can't; BreezeBot will name the ones to open."),
    list,
    h("button", {
      type: "button", class: "btn btn-ghost", style: { marginTop: "12px" },
      onClick: () => {
        const name = `Window ${windows.length + 1}`;
        windows.push({
          id: slug(name, new Set(windows.map((w) => w.id))), name,
          exposure: "exposed", security: "secure", on_bad_wind_sector: false,
        });
        paint();
        later();
      },
    }, "Add a window"),
  );
  return () => later.flush();
}

// ---- Account / About ----------------------------------------------------------

/** Stop the desktop app. It has no window of its own, so this is its only Quit. */
async function quit(root) {
  const sure = await confirmDialog({
    title: "Quit BreezeBot?",
    body: "It stops watching the weather, so you won't be told when to open or close the windows until you start it again.",
    confirm: "Quit", danger: true,
  });
  if (!sure) return;
  try {
    await api.quit();
  } catch (error) {
    toast(error.detail || "Couldn't quit. Please try again.", "error", 6000);
    return;
  }
  // Nothing on this page works any more, so leave nothing to press.
  const heading = h("h1", { tabindex: "-1" }, "BreezeBot is closed");
  mount(root, h("main", { class: "shell" },
    h("div", { class: "empty" }, heading,
      h("p", null, "You can close this tab. To start again, open BreezeBot the way you did before."))));
  heading.focus();
}

function accountPage(root, { onSignedOut }) {
  const session = state.session;
  const rerun = h("button", {
    type: "button", class: "btn btn-ghost",
    onClick: () => { onboardingProgress.set(isHosted() ? 1 : 0); go("#/welcome"); },
  }, "Run setup again");

  if (!isHosted()) {
    page(root, "About", "#/settings",
      h("section", { class: "card" },
        h("dl", { class: "kv" },
          h("dt", null, "Version"), h("dd", null, session.version),
          h("dt", null, "Running"), h("dd", null, "On your own computer"),
          h("dt", null, "Forecast"), h("dd", null, "National Weather Service"),
        )),
      h("p", { class: "small muted", style: { margin: "14px 2px" } },
        "BreezeBot is open source. There is no account: whoever can reach this page can change these settings, so keep it on a network you trust."),
      rerun,
      h("a", { class: "btn btn-ghost", href: "https://github.com/myklob/breezebot#readme", target: "_blank", rel: "noopener" }, "Documentation"),
      session.can_quit ? h("button", { type: "button", class: "btn btn-danger", onClick: () => quit(root) }, "Quit BreezeBot") : null,
    );
    return;
  }

  const user = session.user || {};
  page(root, "Account", "#/settings",
    h("section", { class: "card" },
      h("dl", { class: "kv" },
        h("dt", null, "Email"), h("dd", null, user.email || ""),
        h("dt", null, "Sign-in"), h("dd", null, (user.methods || []).map((m) => METHOD_NAMES[m] || m).join(", ")),
        h("dt", null, "Version"), h("dd", null, session.version),
      )),
    h("div", { style: { marginTop: "14px" } },
      rerun,
      h("button", {
        type: "button", class: "btn",
        onClick: async () => {
          try { await api.auth.logout(); } catch { /* signed out either way */ }
          onSignedOut();
        },
      }, "Sign out"),
      h("button", {
        type: "button", class: "btn btn-danger",
        onClick: async () => {
          const sure = await confirmDialog({
            title: "Delete your account?",
            body: "This removes your address, schedule, history and notification settings from BreezeBot for good. It can't be undone.",
            confirm: "Delete everything", danger: true,
          });
          if (!sure) return;
          try {
            await api.deleteAccount();
            toast("Your account and everything in it has been deleted.", "info", 6000);
            onSignedOut();
          } catch (error) {
            toast(error.detail || "Couldn't delete the account. Please try again.", "error", 6000);
          }
        },
      }, "Delete account"),
    ),
  );
}

// ---- Router -------------------------------------------------------------------

export async function renderSettings(root, section, context) {
  await Promise.all([loadPrefs(true), loadPresets()]);
  switch (section) {
    case "home": return homePage(root);
    case "comfort": return comfortPage(root);
    case "schedule": return schedulePage(root);
    case "notifications": return notificationsPage(root);
    case "warnings": return warningsPage(root);
    case "windows": return windowsPage(root);
    case "account": return accountPage(root, context);
    default: return menu(root);
  }
}
