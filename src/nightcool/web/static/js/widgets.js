// Editors used by both onboarding and settings: comfort presets, the weekly
// schedule, notification channels, and the optional warnings.
import { api } from "./api.js";
import { h, mount, remount, setToggle, stepper, toast, toggle } from "./dom.js";
import { DAYS, fmtClock, fmtNum } from "./format.js";
import { icon } from "./icons.js";
import { loadPrefs, save, saver } from "./prefs.js";
import {
  askToNotify, currentSubscription, disablePush, enablePush, forgetSubscription, pushSupport,
} from "./push.js";
import { isHosted, state } from "./state.js";

// ---- Comfort presets --------------------------------------------------------

const BAND_MIN = 60;
const BAND_MAX = 80;

function bandBar(band) {
  if (!band) return h("div", { class: "temp-band blank" });
  const pct = (t) => Math.min(100, Math.max(0, ((t - BAND_MIN) / (BAND_MAX - BAND_MIN)) * 100));
  const left = pct(band[0]);
  const width = Math.max(4, pct(band[1]) - left);
  return h("div", { class: "temp-band" },
    h("div", { class: "temp-band-range", style: { left: `${left}%`, width: `${width}%` } }));
}

export function presetPicker(presets, selected, onPick) {
  const group = h("div", { role: "radiogroup", "aria-label": "Comfort preset" });
  const cards = presets.map((preset) => {
    const card = h("button", {
      type: "button", class: "comfort-card", role: "radio",
      "aria-checked": preset.key === selected ? "true" : "false",
      dataset: { key: preset.key },
      onClick: () => {
        cards.forEach((c) => c.setAttribute("aria-checked", c === card ? "true" : "false"));
        onPick(preset.key);
      },
    },
      h("div", { class: "cc-title" }, preset.name),
      h("div", { class: "cc-sub" }, preset.tagline),
      bandBar(preset.band_f),
      h("div", { class: "temp-labels", "aria-hidden": "true" },
        ["60°", "65°", "70°", "75°", "80°"].map((t) => h("span", null, t))),
      preset.description ? h("div", { class: "cc-desc" }, preset.description) : null,
    );
    return card;
  });
  group.append(...cards);
  return group;
}

// ---- Weekly schedule --------------------------------------------------------

const DEFAULT_LEAVE = "07:30";

function dayMeta(day) {
  if (day.home_all_day) return "Home all day";
  return day.leave_at ? `Leave ${fmtClock(day.leave_at)}` : "No set leave time";
}

/**
 * Seven rows; tap one to edit it in place. `onChange` gets a partial
 * schedule ({mon: {target_f: 70}}) every time something changes.
 * Returns {el, show}: `show(schedule)` puts other values in the rows.
 */
export function scheduleEditor(schedule, onChange) {
  let local = structuredClone(schedule);
  // Remember a leave time while "home all day" is on, so turning it back
  // off restores what was there.
  const remembered = Object.fromEntries(DAYS.map(([key]) => [key, local[key].leave_at || DEFAULT_LEAVE]));
  let openDay = null;
  const wrap = h("div", { class: "schedule" });

  function change(key, patch) {
    Object.assign(local[key], patch);
    if (patch.leave_at) remembered[key] = patch.leave_at;
    onChange({ [key]: patch });
  }

  function summaryNodes(key, short) {
    const day = local[key];
    return [
      h("span", { class: "day-label" }, short),
      h("span", { class: "day-temp" }, fmtNum(day.target_f), h("span", { class: "deg" }, "°F")),
      h("span", { class: "day-meta" }, dayMeta(day)),
    ];
  }

  function closedRow(key, short, long) {
    const day = local[key];
    return h("button", {
      type: "button",
      class: `day-row ${day.home_all_day ? "home" : ""}`,
      "aria-expanded": "false",
      dataset: { key },
      "aria-label": `${long}: target ${fmtNum(day.target_f)}°F, ${dayMeta(day)}. Edit`,
      onClick: () => { openDay = key; paint(); },
    }, summaryNodes(key, short));
  }

  function openRow(key, short, long) {
    const day = local[key];
    const row = h("div", { class: `day-row editing ${day.home_all_day ? "home" : ""}` });
    const head = h("button", {
      type: "button", class: "day-head", "aria-expanded": "true", "aria-label": `${long}. Done editing`,
      dataset: { key },
      onClick: () => { openDay = null; paint(key); },
    });
    const repaintHead = () => {
      mount(head, summaryNodes(key, short));
      row.classList.toggle("home", local[key].home_all_day);
    };
    repaintHead();

    const time = h("input", {
      type: "time", class: "input input-small", value: day.leave_at || remembered[key],
      "aria-label": `${long} leave time`, dataset: { key: `${key} leave` },
      onChange: (e) => {
        if (!e.target.value) return;
        change(key, { leave_at: e.target.value, home_all_day: false });
        repaintHead();
      },
    });
    const timeLine = h("div", { class: "line", hidden: day.home_all_day },
      h("span", null, "Leave the house at"), time);

    const editor = h("div", { class: "day-editor" },
      h("div", { class: "line" },
        h("span", null, "Cool the house to"),
        stepper(day.target_f, { min: 55, max: 85, label: `${long} target` }, (value) => {
          change(key, { target_f: value });
          repaintHead();
        }),
      ),
      h("div", { class: "line" },
        h("span", null, "Home all day"),
        toggle(day.home_all_day, (on) => {
          change(key, on ? { home_all_day: true } : { home_all_day: false, leave_at: remembered[key] });
          timeLine.hidden = on;
          repaintHead();
        }, `${long}: home all day`),
      ),
      timeLine,
      h("div", { class: "line" },
        h("button", {
          type: "button", class: "link-btn small", dataset: { key: "every day" },
          onClick: () => {
            const source = local[key];
            const patch = {};
            for (const [other] of DAYS) {
              if (other === key) continue;
              const copy = source.home_all_day
                ? { target_f: source.target_f, home_all_day: true }
                : { target_f: source.target_f, home_all_day: false, leave_at: source.leave_at || remembered[key] };
              Object.assign(local[other], copy);
              if (copy.leave_at) remembered[other] = copy.leave_at;
              patch[other] = copy;
            }
            onChange(patch);
            toast(`Copied ${long} to every day.`);
            paint();
          },
        }, "Use this for every day"),
        h("button", { type: "button", class: "btn btn-small", onClick: () => { openDay = null; paint(key); } }, "Done"),
      ),
    );
    row.append(head, editor);
    return row;
  }

  function paint(focusKey = null) {
    remount(wrap, DAYS.map(([key, short, long]) =>
      (key === openDay ? openRow(key, short, long) : closedRow(key, short, long))), focusKey);
  }
  paint();
  return {
    el: wrap,
    show(next) { local = structuredClone(next); paint(); },
  };
}

// ---- Optional warnings ------------------------------------------------------

const COMPASS_POINTS = [
  ["N", 0], ["NE", 45], ["E", 90], ["SE", 135], ["S", 180], ["SW", 225], ["W", 270], ["NW", 315],
];

function nearestPoint(deg) {
  return (Math.round((((deg % 360) + 360) % 360) / 45) % 8) * 45;
}

function compassSelect(value, label, onChange) {
  return h("select", {
    class: "input input-small", "aria-label": label,
    onChange: (e) => onChange(Number(e.target.value)),
  }, COMPASS_POINTS.map(([name, deg]) => h("option", { value: deg, selected: deg === value }, name)));
}

/** One switch with an explanation, and extra controls that appear when on. */
function switchRow({ iconName, title, desc, on, onToggle, extra, disabled = false }) {
  const extraEl = extra ? h("div", { class: "toggle-extra", hidden: !on }, extra) : null;
  const control = toggle(on, async (next, el) => {
    if (extraEl) extraEl.hidden = !next;
    try {
      await onToggle(next, el);
    } catch {
      setToggle(el, !next);
      if (extraEl) extraEl.hidden = next;
    }
  }, title, disabled);
  return h("div", { class: "toggle-row stacked" },
    h("div", { class: "toggle-icon" }, icon(iconName)),
    h("div", { class: "toggle-text" },
      h("div", { class: "toggle-title" }, title),
      h("div", { class: "toggle-desc" }, desc)),
    control,
    extraEl,
  );
}

const DEFAULT_DEW_POINT_F = 60;
const DEFAULT_MAX_AQI = 100;
const DEFAULT_SECTOR = [270, 0];

/**
 * Rain, gusts, wind direction, humid air, air quality. All optional and off
 * until someone turns them on; each saves as it is changed.
 */
export function warningToggles() {
  const wrap = h("div", null);
  // Switches and limits go through one saver, so a switch turned off right
  // after its limit was changed stays off.
  const changes = saver({ onFailed: paint });
  function paint() { remount(wrap, warningRows(changes)); }
  paint();
  return wrap;
}

function warningRows(changes) {
  const { warnings: w, gating: g } = changes.view();

  let sector = w.bad_wind_sector_deg
    ? [nearestPoint(w.bad_wind_sector_deg[0]), nearestPoint(w.bad_wind_sector_deg[1])]
    : [...DEFAULT_SECTOR];
  let dewLimit = g.max_dew_point_f ?? DEFAULT_DEW_POINT_F;
  let aqiLimit = g.max_aqi ?? DEFAULT_MAX_AQI;

  return [
    switchRow({
      iconName: "rain",
      title: "Rain coming",
      desc: "Skip windows that are open to the weather when rain is likely.",
      on: w.warn_on_rain,
      onToggle: (on) => changes.now({ warnings: { warn_on_rain: on } }),
      extra: h("div", { class: "line", style: { display: "flex", justifyContent: "space-between", alignItems: "center", gap: "10px" } },
        h("span", null, "Skip when the chance of rain is over"),
        stepper(w.max_rain_chance_pct, { min: 5, max: 95, step: 5, unit: "%", label: "rain chance limit" },
          (value) => changes.later({ warnings: { max_rain_chance_pct: value } }))),
    }),
    switchRow({
      iconName: "wind",
      title: "High wind gusts",
      desc: "Skip windows with loose papers or light curtains nearby when it's gusty.",
      on: w.warn_on_gusts,
      onToggle: (on) => changes.now({ warnings: { warn_on_gusts: on } }),
      extra: h("div", { class: "line", style: { display: "flex", justifyContent: "space-between", alignItems: "center", gap: "10px" } },
        h("span", null, "Skip when gusts are over"),
        stepper(w.max_gust_mph, { min: 5, max: 60, step: 1, unit: " mph", label: "gust limit" },
          (value) => changes.later({ warnings: { max_gust_mph: value } }))),
    }),
    switchRow({
      iconName: "compass",
      title: "Bad wind direction",
      desc: "Keep closed when the wind blows from a direction you'd rather not breathe: smoke, a busy road, a neighbor's grill.",
      on: w.bad_wind_sector_deg !== null,
      onToggle: (on) => changes.now({ warnings: { bad_wind_sector_deg: on ? sector : null } }),
      extra: h("div", { style: { display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap" } },
        h("span", null, "Wind from"),
        compassSelect(sector[0], "Sector starts at", (deg) => {
          sector = [deg, sector[1]];
          changes.later({ warnings: { bad_wind_sector_deg: sector } });
        }),
        h("span", null, "clockwise through"),
        compassSelect(sector[1], "Sector ends at", (deg) => {
          sector = [sector[0], deg];
          changes.later({ warnings: { bad_wind_sector_deg: sector } });
        }),
      ),
    }),
    switchRow({
      iconName: "drop",
      title: "Humid air",
      desc: "Cool but muggy air isn't worth letting in: a 70°F night with a 70°F dew point feels like a swamp, and the damp stays in the house.",
      on: g.max_dew_point_f !== null,
      onToggle: (on) => changes.now({ gating: { max_dew_point_f: on ? dewLimit : null } }),
      extra: h("div", { class: "line", style: { display: "flex", justifyContent: "space-between", alignItems: "center", gap: "10px" } },
        h("span", null, "Keep closed when the dew point is over"),
        stepper(dewLimit, { min: 45, max: 75, step: 1, label: "dew point limit" }, (value) => {
          dewLimit = value;
          changes.later({ gating: { max_dew_point_f: value } });
        })),
    }),
    switchRow({
      iconName: "haze",
      title: "Air quality and smoke",
      desc: "Keep closed when the outdoor air is unhealthy. Worth having during wildfire season.",
      on: g.max_aqi !== null,
      onToggle: (on) => changes.now({ gating: { max_aqi: on ? aqiLimit : null } }),
      extra: h("div", null,
        h("div", { class: "line", style: { display: "flex", justifyContent: "space-between", alignItems: "center", gap: "10px" } },
          h("span", null, "Keep closed when the AQI is over"),
          stepper(aqiLimit, { min: 50, max: 300, step: 10, unit: " AQI", label: "air quality limit" }, (value) => {
            aqiLimit = value;
            changes.later({ gating: { max_aqi: value } });
          })),
        h("p", { class: "muted small", style: { marginTop: "8px" } },
          "50 and under is good air; over 100 is unhealthy for sensitive groups; over 150 is unhealthy for everyone."),
      ),
    }),
  ];
}

// ---- Notification channels --------------------------------------------------

const hiddenChannel = (name) => name === "console";

const CHANNEL_NAMES = { web_push: "browser", ntfy: "ntfy", pushover: "Pushover", email: "email" };
export const channelName = (name) => CHANNEL_NAMES[name] || name;

const switchedOn = (prefs) => (prefs.notifications.services || []).filter((name) => !hiddenChannel(name));

/** The channels that reach someone. The console fallback doesn't, and nor
 *  does browser push once the last browser signed up for it is gone. */
export function chosenChannels(prefs) {
  const browsers = prefs.notifications.web_push?.subscriptions || 0;
  return switchedOn(prefs).filter((name) => name !== "web_push" || browsers > 0);
}

/** The channel list with one more, or one fewer. Always worked out from
 *  settings that were just loaded: see `save` in prefs.js. */
function servicesWith(prefs, name, on) {
  const n = prefs.notifications;
  const chosen = new Set(switchedOn(prefs));
  if (on) chosen.add(name); else chosen.delete(name);
  const list = [...chosen];
  // The self-hosted daemon always needs somewhere to write; with nothing
  // chosen it goes back to printing in its own log.
  if (!list.length && (n.available || []).includes("console")) return ["console"];
  return list;
}

/** Switch a channel on or off, along with any `settings` it needs. */
function setChannel(name, on, settings = {}) {
  return save((prefs) => ({ notifications: { ...settings, services: servicesWith(prefs, name, on) } }));
}

/** With the last browser gone, the channel goes off too: it would tell nobody. */
async function dropUnusedPush() {
  const fresh = await loadPrefs(true);
  if (!fresh.notifications.web_push?.subscriptions && switchedOn(fresh).includes("web_push")) {
    await setChannel("web_push", false);
  }
}

// What ntfy accepts, and so do both backends.
const NTFY_TOPIC = /^[A-Za-z0-9_-]{1,64}$/;

function suggestTopic() {
  const bytes = crypto.getRandomValues(new Uint8Array(8));
  return `breezebot-${Array.from(bytes, (b) => b.toString(36).padStart(2, "0")).join("").slice(0, 12)}`;
}

function textField(label, props) {
  const input = h("input", { class: "input", ...props });
  return { input, el: h("div", { class: "field" }, h("label", null, label, input)) };
}

/**
 * The list of notification channels. `compact` (onboarding) leaves out the
 * mail-server form, which is a settings-page job.
 */
export function notificationChannels({ compact = false, onChange = () => {} } = {}) {
  const wrap = h("div", null);
  const prefs = () => state.prefs;
  const available = () => (prefs().notifications.available || []).filter((name) => !hiddenChannel(name));
  const isOn = (name) => chosenChannels(prefs()).includes(name);
  const changed = () => { onChange(prefs()); };

  // -- Browser push: per device, so the switch follows this browser's own
  //    subscription rather than just the account setting.
  function pushRow() {
    const support = pushSupport();
    const n = prefs().notifications;
    const others = n.web_push?.subscriptions || 0;
    const desc = h("div", { class: "toggle-desc" },
      support.supported ? "Notifications on this device, through your browser." : support.reason);

    // Several requests each way, so a second tap waits for the first to be done.
    let working = null;
    function inTurn(job) {
      // Straight away if possible: browsers only ask for permission after a tap.
      const mine = working ? working.then(job) : job();
      working = mine;
      mine.then(() => { if (working === mine) working = null; });
      return mine;
    }

    const row = switchRow({
      iconName: "bell",
      title: "This device",
      desc,
      on: false,
      disabled: !support.supported,
      onToggle: (on, el) => inTurn(async () => {
        try {
          if (on) {
            await askToNotify();
            try {
              await setChannel("web_push", true);
              await enablePush();
            } catch (error) {
              // Leave nothing half on.
              await disablePush().catch(forgetSubscription);
              await dropUnusedPush().catch(() => {});
              throw error;
            }
            toast("Notifications are on for this device.");
          } else {
            await disablePush();
            await dropUnusedPush();
          }
          await loadPrefs(true);
        } catch (error) {
          if (!error.reported && error.status !== 401) {
            toast(error.message || "Couldn't change notifications on this device.", "error", 6000);
          }
          // Part of it may have worked, so ask the browser instead of assuming.
          setToggle(el, Boolean(await currentSubscription()));
        }
        if (state.prefs) changed();
      }),
    });
    const control = row.querySelector(".toggle");
    if (support.supported) {
      currentSubscription().then((sub) => {
        const on = Boolean(sub) && isOn("web_push");
        setToggle(control, on);
        if (!on && others > 0) {
          mount(desc, `Notifications on this device. ${others} other ${others === 1 ? "device is" : "devices are"} already signed up.`);
        }
      });
    }
    return row;
  }

  function ntfyRow() {
    const storedTopic = () => prefs()?.notifications.ntfy_topic;
    const topicInput = h("input", {
      class: "input", value: storedTopic() || suggestTopic(),
      spellcheck: "false", autocapitalize: "off", autocomplete: "off", "aria-label": "ntfy topic",
      onChange: () => {
        topicInput.value = topicInput.value.trim() || storedTopic() || suggestTopic();
        if (row.querySelector(".toggle").getAttribute("aria-checked") !== "true") return;   // Goes with the switch.
        store(save({ notifications: { ntfy_topic: topicInput.value } })).catch(() => {});
      },
    });
    // Once every save is answered, show the topic alerts really go to, unless
    // the field has been edited again since.
    let saving = 0;
    async function store(saved) {
      const shown = topicInput.value;
      saving += 1;
      try {
        await saved;
      } finally {
        saving -= 1;
        if (!saving && storedTopic() && topicInput.value === shown) topicInput.value = storedTopic();
      }
      changed();
    }
    const row = switchRow({
      iconName: "megaphone",
      title: "ntfy",
      desc: "A free, open-source notification app. No account needed.",
      on: isOn("ntfy"),
      onToggle: (on) => {
        // A name ntfy won't take can't be put right while the field is hidden.
        if (on && !NTFY_TOPIC.test(topicInput.value)) topicInput.value = suggestTopic();
        return store(setChannel("ntfy", on, on ? { ntfy_topic: topicInput.value } : {}));
      },
      extra: h("div", null,
        h("p", { style: { marginBottom: "8px" } },
          "Install the ntfy app on your phone and subscribe to this topic. Anyone who knows the name can read your alerts, so keep it hard to guess."),
        topicInput,
      ),
    });
    return row;
  }

  function pushoverRow() {
    const n = prefs().notifications;
    const user = textField("User key", { autocomplete: "off", spellcheck: "false" });
    const token = textField("App token", { autocomplete: "off", spellcheck: "false" });
    const form = h("div", null,
      h("p", { style: { marginBottom: "8px" } },
        n.pushover_configured
          ? "Your Pushover keys are saved. Enter new ones only to replace them."
          : "From your Pushover dashboard: your user key, and the token of an application you create for BreezeBot."),
      user.el, token.el,
      h("button", {
        type: "button", class: "btn btn-small", dataset: { key: "save pushover" },
        onClick: async () => {
          const u = user.input.value.trim();
          const t = token.input.value.trim();
          if (!u || !t) { toast("Enter both the user key and the app token.", "error"); return; }
          try {
            await setChannel("pushover", true, { pushover_user_key: u, pushover_app_token: t });
          } catch { return; }   // Already reported.
          user.input.value = ""; token.input.value = "";
          toast("Pushover is set up.");
          paint();
          changed();
        },
      }, "Save keys"),
    );
    return switchRow({
      iconName: "bolt",
      title: "Pushover",
      desc: "A paid app (one-time fee) that's very dependable for alerts.",
      on: isOn("pushover"),
      onToggle: async (on) => {
        if (on && !prefs().notifications.pushover_configured) {
          // Nothing to save yet: the keys come first.
          return;
        }
        await setChannel("pushover", on);
        changed();
      },
      extra: form,
    });
  }

  function emailRow() {
    const n = prefs().notifications;
    const email = n.email || {};
    if (isHosted()) {
      return switchRow({
        iconName: "mail",
        title: "Email",
        desc: email.to_addr ? `To ${email.to_addr}. A backup: mail can take a few minutes.` : "A backup: mail can take a few minutes.",
        on: isOn("email"),
        onToggle: async (on) => {
          await setChannel("email", on);
          changed();
        },
      });
    }
    const configured = Boolean(email.smtp_host && email.to_addr);
    if (compact && !configured) return null;
    const to = textField("Send to", { type: "email", value: email.to_addr || "", autocomplete: "email" });
    const from = textField("Send from", { type: "email", value: email.from_addr || "" });
    const host = textField("Mail server (SMTP host)", { value: email.smtp_host || "", spellcheck: "false", autocapitalize: "off" });
    const port = textField("Port", { type: "number", value: email.smtp_port || 587, min: 1, max: 65535 });
    const username = textField("Username", { value: email.username || "", autocomplete: "off", spellcheck: "false" });
    const password = textField(email.password_set ? "Password (saved; enter to replace)" : "Password",
      { type: "password", autocomplete: "new-password" });
    const form = compact ? null : h("div", null,
      h("p", { style: { marginBottom: "8px" } },
        "BreezeBot sends mail through a mail server you already have an account on. Most providers want an app password here, not your normal one."),
      to.el, from.el,
      h("div", { class: "inline-fields", style: { marginBottom: "14px" } }, host.el, port.el),
      username.el, password.el,
      h("button", {
        type: "button", class: "btn btn-small", dataset: { key: "save email" },
        onClick: async () => {
          const patch = {
            to_addr: to.input.value.trim(), from_addr: from.input.value.trim() || to.input.value.trim(),
            smtp_host: host.input.value.trim(), smtp_port: Number(port.input.value) || 587,
            username: username.input.value.trim() || null,
          };
          if (!patch.to_addr || !patch.smtp_host) { toast("Enter at least an address and a mail server.", "error"); return; }
          if (password.input.value) patch.password = password.input.value;
          try { await setChannel("email", true, { email: patch }); } catch { return; }   // Already reported.
          password.input.value = "";
          toast("Email is set up.");
          paint();
          changed();
        },
      }, "Save email settings"),
    );
    return switchRow({
      iconName: "mail",
      title: "Email",
      desc: "A backup channel: mail can take a few minutes.",
      on: isOn("email"),
      onToggle: async (on) => {
        if (on && !configured) return;
        await setChannel("email", on);
        changed();
      },
      extra: form,
    });
  }

  const builders = { web_push: pushRow, ntfy: ntfyRow, pushover: pushoverRow, email: emailRow };

  function paint() {
    remount(wrap, available().map((name) => (builders[name] ? builders[name]() : null)));
  }
  paint();
  return wrap;
}

/** "Send a test" — returns a button that reports what happened. */
export function testButton() {
  const button = h("button", {
    type: "button", class: "btn btn-ghost",
    onClick: async () => {
      button.disabled = true;
      try {
        const result = await api.testNotification();
        const names = (result.services || []).filter((name) => !hiddenChannel(name));
        const failed = result.problems || [];
        if (failed.length) {
          toast(names.length
            ? `Sent by ${names.map(channelName).join(" and ")}. This didn't work: ${failed.join("; ")}`
            : `The test didn't reach you: ${failed.join("; ")}`, "error", 9000);
        } else {
          toast(names.length ? "Test sent. It should arrive in a few seconds." : "No channel is switched on, so nobody was told. Switch one on above.");
        }
      } catch (error) {
        if (error.status !== 401) toast(error.detail || "The test couldn't be sent.", "error", 7000);
      } finally {
        button.disabled = false;
      }
    },
  }, icon("bell", 16), "Send a test notification");
  return button;
}
