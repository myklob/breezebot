// Settings: a menu, and one page per topic. Everything saves as you change it.
import { api } from "../api.js";
import { confirmDialog, h, mount, remount, stepper, toast, toggle } from "../dom.js";
import { ago, fmtNum } from "../format.js";
import { icon } from "../icons.js";
import { debounce, loadPrefs, save, saver } from "../prefs.js";
import { currentSubscription } from "../push.js";
import { go, isHosted, loadPresets, onboardingProgress, pendingLink, state } from "../state.js";
import {
  channelName, chosenChannels, notificationChannels, presetPicker, scheduleEditor, stopPushHere, testButton,
  warningToggles,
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
          h("span", null, "BreezeBot was started without a config file it can write to, so nothing you change here can be saved."))
      : null,
    h("nav", { class: "menu", "aria-label": "Settings" },
      item("#/settings/home", "home", "Home", prefs.location?.address || "Where the house is, and how warm it is inside"),
      item("#/settings/comfort", "thermometer", "Comfort", presetName),
      item("#/settings/schedule", "calendar", "Weekly schedule", "Targets and when you leave, day by day"),
      item("#/settings/notifications", "bell", "Notifications",
        channels.length ? `On: ${channels.map(channelName).join(", ")}` : "Off"),
      item("#/settings/warnings", "alert", "Warnings",
        warningsOn ? `${warningsOn} of 5 on` : "Rain, wind, humid air, air quality. All off"),
      item("#/settings/windows", "window", "Windows",
        `${prefs.windows.length} ${prefs.windows.length === 1 ? "window" : "windows"}`),
      item("#/settings/account", "user", isHosted() ? "Account" : "About", isHosted() ? state.session.user?.email || "" : `Version ${state.session.version}`),
    ),
  );
}

// ---- Home ---------------------------------------------------------------------

/** The indoor temperature: a stepper if it is typed in, else what the sensor says. */
function indoorCard() {
  const card = h("section", { class: "card" });
  const { indoor } = state.prefs;
  const degrees = (value) => h("span", { class: "day-temp" }, value, h("span", { class: "deg" }, "°F"));

  if (indoor.source !== "manual") {
    const show = (desc, value) => mount(card, line("Indoor temperature", desc, degrees(value)));
    const source = indoor.source.replace(/_/g, " ");
    show(`Read automatically (${source}). Change the source in the config file.`, "–");
    api.status().then((status) => {
      const now = status.indoor;
      if (!now) return;
      const problem = (status.problems || []).find((p) => p.source === "indoor");
      show(problem ? problem.message : `Read automatically (${source}). Change the source in the config file.`,
        fmtNum(now.temperature_f, 1));
    }).catch(() => {});   // The dash says it: no reading to show.
    return card;
  }

  let value;
  const saveIndoor = debounce(async () => {
    const sent = value;
    try {
      await api.setIndoor(sent);
      await loadPrefs(true);
      toast("Indoor temperature updated.");
    } catch (error) {
      toast(error.detail || "Couldn't save that.", "error");
    }
    if (value === sent) paint();   // Unless it has been changed again since.
  }, 700);
  function paint() {
    const now = state.prefs.indoor;
    remount(card, line("Indoor temperature",
      now.updated_at
        ? `You set this ${ago(now.updated_at)}. BreezeBot works out roughly where it has got to since. Enter it again if that looks wrong.`
        : "What your thermostat says. BreezeBot can't measure it, so it's using a guess until you set it.",
      stepper(now.temperature_f ?? now.default_f ?? 72, { min: 40, max: 100, step: 0.5, label: "indoor temperature" },
        (next) => { value = next; saveIndoor(); })));
  }
  paint();
  return card;
}

function homePage(root) {
  page(root, "Home", "#/settings",
    h("h2", { class: "section-title" }, "Address"),
    h("p", { class: "subtitle" }, "The forecast comes from the National Weather Service for this spot."),
    h("div", { style: { display: "flex", flexDirection: "column" } },
      addressForm({
        submitLabel: "Save address",
        onSaved: async () => { toast("Address saved."); },
      })),
    h("h2", { class: "section-title" }, "Inside"),
    indoorCard(),
  );
}

// ---- Comfort ------------------------------------------------------------------

function comfortPage(root) {
  const { presets } = state;
  const pickerSlot = h("div", null);
  const numbersSlot = h("div", null);

  const changes = saver({
    // Hand-tuned numbers may no longer match the preset they started from.
    onSaved: () => paintPicker(),
    onFailed: () => { paintPicker(); paintNumbers(); },
  });

  function paintPicker() {
    remount(pickerSlot, presetPicker(presets, state.prefs.preset, async (key) => {
      try {
        // A preset replaces the numbers below, so one changed just before
        // has to be saved before it, not after.
        await changes.flush().catch(() => {});
        await save({ preset: key });
        if (key !== "custom") toast(`Switched to ${presets.find((p) => p.key === key).name}. Your week now uses its numbers.`);
        paintNumbers();
      } catch { paintPicker(); }
    }));
  }

  function paintNumbers() {
    const p = changes.view();
    remount(numbersSlot, h("section", { class: "card" },
      line("Never cool the house below", "If it gets this cool inside, BreezeBot says to close up.",
        stepper(p.comfort_floor.min_indoor_f, { min: 50, max: 80, label: "comfort floor" },
          (value) => changes.later({ comfort_floor: { min_indoor_f: value } }))),
      line("Don't let in air colder than", "Below this, outside air is too cold to be pleasant.",
        stepper(p.prefs.min_tolerable_outdoor_f, { min: 30, max: 70, label: "coldest outdoor air" },
          (value) => changes.later({ prefs: { min_tolerable_outdoor_f: value } }))),
      line("Outside must be cooler by", "How much cooler than inside before it's worth opening. Stops back-and-forth alerts.",
        stepper(p.prefs.hysteresis_f, { min: 0, max: 10, step: 0.5, unit: "°", label: "minimum difference" },
          (value) => changes.later({ prefs: { hysteresis_f: value } }))),
    ));
  }

  paintPicker();
  paintNumbers();
  page(root, "Comfort", "#/settings",
    h("p", { class: "subtitle" }, "A preset sets your nightly target, the comfort floor and the coldest air to let in. Per-day targets are under Weekly schedule."),
    pickerSlot,
    h("h2", { class: "section-title" }, "Fine tuning"),
    numbersSlot,
  );
}

// ---- Schedule -----------------------------------------------------------------

function schedulePage(root) {
  const changes = saver({ ms: 600, onFailed: () => editor.show(changes.view().schedule) });
  const editor = scheduleEditor(state.prefs.schedule, (patch) => changes.later({ schedule: patch }));
  page(root, "Weekly schedule", "#/settings",
    h("p", { class: "subtitle" }, "How cool you want the house by morning, and when you head out. Close the windows on your way out. BreezeBot tells you if it warms up well before that."),
    editor.el,
  );
}

// ---- Notifications ------------------------------------------------------------

function notificationsPage(root) {
  const show = () => {
    const { prefs } = changes.view();
    start.value = prefs.quiet_hours_start;
    end.value = prefs.quiet_hours_end;
  };
  const changes = saver({ onFailed: () => show() });
  const timeInput = (key, label) => h("input", {
    type: "time", class: "input input-small", "aria-label": label,
    onChange: (e) => { if (e.target.value) changes.later({ prefs: { [key]: e.target.value } }); },
  });
  const start = timeInput("quiet_hours_start", "Quiet hours start");
  const end = timeInput("quiet_hours_end", "Quiet hours end");
  show();

  page(root, "Notifications", "#/settings",
    h("p", { class: "subtitle" }, "One message when it's time to open the windows, one when it's time to close them."),
    notificationChannels(),
    h("div", { style: { margin: "10px 0 0" } }, testButton()),
    h("h2", { class: "section-title" }, "Quiet hours"),
    h("section", { class: "card time-range" },
      line("Don't suggest opening between", "You won't be told to open the windows during these hours. Alerts to close them still come through.",
        h("span", { class: "times" }, start, h("span", { class: "muted" }, "and"), end))),
  );
}

// ---- Warnings -----------------------------------------------------------------

function warningsPage(root) {
  page(root, "Warnings", "#/settings",
    h("p", { class: "subtitle" }, "Extra things to check before letting the outside in. All optional; turn on what matters at your house."),
    warningToggles(),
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
  let windows = state.prefs.windows;
  const list = h("div", null);

  // The server replaces the whole list, so what's kept here is the changes
  // (each a function from list to list), to make to the list as it is when
  // they are saved. A window added on another device stays.
  let edits = [];
  const later = debounce(async () => {
    const batch = edits;
    edits = [];
    try {
      await save((prefs) => ({ windows: batch.reduce((all, edit) => edit(all), prefs.windows) }));
    } catch { /* already reported */ }
    if (edits.length || JSON.stringify(windows) === JSON.stringify(state.prefs.windows)) return;
    windows = state.prefs.windows;
    paint();
  }, 600);
  function change(edit) {
    windows = edit(windows);
    edits.push(edit);
    later();
  }
  const update = (id, patch) => change((all) => all.map((win) => (win.id === id ? { ...win, ...patch } : win)));
  const sectorSet = state.prefs.warnings.bad_wind_sector_deg !== null;

  function card(win) {
    return h("section", { class: "card window-card" },
      h("div", { class: "head" },
        h("input", {
          class: "input", value: win.name, "aria-label": "Window name", maxlength: 60, dataset: { key: `${win.id} name` },
          onChange: (e) => {
            const name = e.target.value.trim();
            if (name) update(win.id, { name });
            else e.target.value = windows.find((w) => w.id === win.id)?.name ?? win.name;
          },
        }),
        h("button", {
          type: "button", class: "icon-btn", "aria-label": `Remove ${win.name}`, disabled: windows.length === 1,
          onClick: () => { change((all) => all.filter((w) => w.id !== win.id)); paint(); },
        }, icon("trash", 16)),
      ),
      h("div", null,
        h("div", { class: "field-label" }, "If it rains"),
        segmented(EXPOSURES, win.exposure, "Rain exposure", (exposure) => update(win.id, { exposure }))),
      h("div", null,
        h("div", { class: "field-label" }, "If it's gusty"),
        segmented(SECURITIES, win.security, "Gust safety", (security) => update(win.id, { security }))),
      sectorSet
        ? h("div", { class: "setting-line" },
            h("div", { class: "text" },
              h("div", { class: "name" }, "Faces the bad wind direction"),
              h("div", { class: "desc" }, "Mark only the windows that face it, and the others can still open when the wind is wrong.")),
            toggle(win.on_bad_wind_sector, (on) => update(win.id, { on_bad_wind_sector: on }), `${win.name} faces the bad wind direction`))
        : null,
    );
  }

  function paint() {
    remount(list, windows.map(card));
  }
  paint();

  page(root, "Windows", "#/settings",
    h("p", { class: "subtitle" }, "One entry is enough. Add more if some windows can stay open in rain or wind when others can't; BreezeBot will name the ones to open."),
    list,
    h("button", {
      type: "button", class: "btn btn-ghost", style: { marginTop: "12px" },
      onClick: () => {
        const name = `Window ${windows.length + 1}`;
        change((all) => [...all, {
          id: slug(name, new Set(all.map((w) => w.id))), name,
          exposure: "exposed", security: "secure", on_bad_wind_sector: false,
        }]);
        paint();
      },
    }, "Add a window"),
  );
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
        onClick: async (event) => {
          const button = event.currentTarget;
          button.disabled = true;
          // Whoever uses this browser next shouldn't get this household's alerts.
          if (await currentSubscription()) await stopPushHere().catch(() => {});
          try {
            await api.auth.logout();
          } catch (error) {
            toast(`You're still signed in. ${error.detail || "Please try again."}`, "error", 6000);
            button.disabled = false;
            return;
          }
          pendingLink.clear();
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
            // The server has forgotten this browser; the browser should forget too.
            await (await currentSubscription())?.unsubscribe().catch(() => {});
            pendingLink.clear();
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
  if (!context.isCurrent()) return;   // They've gone somewhere else meanwhile.
  switch (section) {
    case "home": homePage(root); break;
    case "comfort": comfortPage(root); break;
    case "schedule": schedulePage(root); break;
    case "notifications": notificationsPage(root); break;
    case "warnings": warningsPage(root); break;
    case "windows": windowsPage(root); break;
    case "account": accountPage(root, context); break;
    default: menu(root);
  }
}
