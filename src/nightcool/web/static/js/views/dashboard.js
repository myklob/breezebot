// The dashboard. The status pill is the point of the whole app: one verb,
// then the reasons for it directly underneath.
import { api } from "../api.js";
import { h, mount, remount, stepper, toast } from "../dom.js";
import { ago, aqiFeel, dewPointFeel, fmtNum, fmtTemp, fmtTime, fmtWeekday, humanizeTimes } from "../format.js";
import { headline, indoorNow, reasoningChips } from "../gates.js";
import { icon } from "../icons.js";
import { loadPrefs } from "../prefs.js";
import { installHint, isHosted, state } from "../state.js";
import { timelineChart } from "../chart.js";
import { chosenChannels } from "../widgets.js";

const REFRESH_MS = 60_000;
const STALE_INDOOR_HOURS = 12;

// Chrome fires this when the app can be installed; keep it for our button.
let installPrompt = null;
window.addEventListener("beforeinstallprompt", (event) => {
  event.preventDefault();
  installPrompt = event;
});

function metric(label, value, unit, sub, { tone = "", onClick = null, hint = null } = {}) {
  const children = [
    h("div", { class: "label metric-label" }, h("span", null, label), hint),
    h("div", { class: "metric-val" }, value, h("span", { class: "unit" }, unit)),
    h("div", { class: `metric-sub ${tone}` }, sub),
  ];
  return onClick
    ? h("button", { type: "button", class: "metric", onClick, dataset: { key: label }, "aria-label": `${label}: ${value}${unit}. ${sub}. Change` }, children)
    : h("div", { class: "metric" }, children);
}

function trend(forecast) {
  if (!forecast || forecast.length < 2) return "";
  const delta = forecast[1].temp_f - forecast[0].temp_f;
  if (Math.abs(delta) < 0.5) return "steady";
  return `${delta < 0 ? "↓" : "↑"} ${fmtNum(Math.abs(delta))}° next hour`;
}

function indoorDialog(current, onSaved) {
  let value = Math.round(current * 2) / 2;
  // A toast would be hidden behind the dialog, so what went wrong is said here.
  const failure = h("div", { role: "alert" });
  const dialog = h("dialog", { class: "sheet" },
    h("h2", null, "Indoor temperature"),
    h("p", null, "What does your thermostat say right now? BreezeBot uses this to decide whether opening up is worth it."),
    h("div", { style: { textAlign: "center", marginBottom: "18px" } },
      stepper(value, { min: 40, max: 100, step: 0.5, label: "indoor temperature" }, (v) => { value = v; })),
    failure,
    h("div", { class: "btn-row" },
      h("button", { type: "button", class: "btn btn-ghost", onClick: () => dialog.close() }, "Cancel"),
      h("button", {
        type: "button", class: "btn btn-primary",
        onClick: async () => {
          mount(failure);
          try {
            await api.setIndoor(value);
          } catch (error) {
            mount(failure, h("div", { class: "notice error" }, icon("alert", 16),
              h("span", null, error.detail || "Couldn't save that.")));
            return;
          }
          dialog.close();
          onSaved();
        },
      }, "Save"),
    ),
  );
  dialog.addEventListener("close", () => {
    dialog.remove();
    // The browser puts focus back on the tile, unless a refresh replaced it.
    if (document.activeElement === document.body) {
      document.querySelector('[data-key="Indoor"]')?.focus({ preventScroll: true });
    }
  });
  document.body.append(dialog);
  dialog.showModal();
}

function statusPill(status) {
  const head = headline(status);
  return h("section", {
    class: `status-pill tone-${head.tone} ${head.urgent ? "urgent" : ""}`,
    "aria-live": "polite", "aria-label": "What to do now",
  },
    h("div", { class: "status-eyebrow" }, head.urgent ? "▴ " : "", head.eyebrow),
    h("div", { class: "status-big" }, head.title),
    h("div", { class: "status-reason" }, head.reason),
  );
}

function chipRow(status, prefs) {
  const chips = reasoningChips(status, prefs);
  if (!chips.length) return null;
  return h("ul", { class: "chips", "aria-label": "Why", style: { listStyle: "none", padding: 0 } },
    chips.map((chip) => h("li", { class: `chip ${chip.state === "info" ? "" : chip.state}`, title: chip.detail },
      chip.label,
      h("span", { class: "sr-only" }, chip.state === "ok" ? " (fine)" : chip.state === "bad" ? " (a problem)" : ""),
    )));
}

function headsUp(status) {
  const notes = [...(status.decision?.warnings || [])];
  for (const problem of status.problems || []) notes.push(problem.message);
  if (!notes.length) return null;
  return h("ul", { class: "heads-up", "aria-label": "Heads up" },
    notes.map((note) => h("li", null, icon("alert", 15), h("span", null, humanizeTimes(note)))));
}

function metrics(status, prefs, refresh) {
  const out = status.outdoor;
  const indoor = status.indoor || {};
  // What someone typed in, or stands in for a sensor that isn't answering.
  const guess = indoor.source === "fallback";
  const typed = guess || prefs.indoor?.source === "manual";
  let indoorSub = "from your sensor";
  let indoorTone = "";
  if (guess) {
    indoorSub = `sensor not answering. ${indoor.updated_at ? "Tap to update" : "Tap to set it"}`;
    indoorTone = "warn";
  } else if (typed) {
    if (!indoor.updated_at) {
      indoorSub = "a guess. Tap to set it";
      indoorTone = "warn";
    } else {
      // Measure against the server's clock, which is the one that stamped it.
      const now = new Date(status.now).getTime();
      const hours = (now - new Date(indoor.updated_at).getTime()) / 3_600_000;
      const { f: estimate, estimated } = indoorNow(status);
      indoorSub = `${estimated ? `about ${fmtNum(estimate)}° by now, ` : ""}set ${ago(indoor.updated_at, now)}`;
      if (hours > STALE_INDOOR_HOURS) { indoorSub += ". Tap to update"; indoorTone = "warn"; }
    }
  }
  const dew = dewPointFeel(out?.dew_point_f);
  const hasAqi = out && out.aqi !== null && out.aqi !== undefined;
  const air = hasAqi ? aqiFeel(out.aqi_category) : { text: "no reading", tone: "" };

  return h("div", { class: "metric-grid" },
    metric("Outdoor", fmtNum(out?.temp_f), "°F", out ? trend(status.forecast) : "no forecast"),
    metric("Indoor", fmtTemp(indoor.temperature_f), "°F", indoorSub, {
      tone: indoorTone,
      onClick: typed ? () => indoorDialog(indoor.temperature_f ?? 72, refresh) : null,
      hint: typed ? h("span", { "aria-hidden": "true" }, "edit") : null,
    }),
    metric("Dew point", fmtNum(out?.dew_point_f), "°F", dew.text, { tone: dew.tone }),
    metric("Air quality", hasAqi ? fmtNum(out.aqi) : "–", "AQI", air.text, { tone: air.tone }),
  );
}

function chartCard(status) {
  return h("section", { class: "strip-card" },
    h("div", { class: "label strip-title" }, "Next 24 hours"),
    timelineChart(status.timeline, { timeZone: status.timezone, target: status.target_f ?? status.today?.target_f }),
    h("div", { class: "legend", "aria-hidden": "true" },
      h("span", null, h("i", { class: "l-in" }), "Indoor (projected)"),
      h("span", null, h("i", { class: "l-out" }), "Outdoor"),
      h("span", null, h("i", { class: "l-open" }), "Windows open"),
      h("span", null, h("i", { class: "l-target" }), "Target"),
    ),
  );
}

function nudges(prefs, repaint) {
  const cards = [];
  if (!chosenChannels(prefs).length) {
    cards.push(h("a", { class: "menu-item", href: "#/settings/notifications", dataset: { key: "notify" } },
      h("div", { class: "toggle-icon" }, icon("bell")),
      h("div", { class: "toggle-text" },
        h("div", { class: "toggle-title" }, "Turn on notifications"),
        h("div", { class: "toggle-desc" }, "So you hear about it when it's time, without checking this page.")),
      h("span", { class: "chev" }, icon("chevron", 16)),
    ));
  }
  if (installPrompt && !installHint.dismissed()) {
    cards.push(h("div", { class: "card install-hint" },
      h("p", null, "Install BreezeBot so it opens like an app."),
      h("button", {
        type: "button", class: "btn btn-small btn-primary", dataset: { key: "install" },
        onClick: async () => {
          const prompt = installPrompt;
          installPrompt = null;
          prompt.prompt();
          await prompt.userChoice;
          repaint();
        },
      }, "Install"),
      h("button", {
        type: "button", class: "btn btn-small btn-ghost", "aria-label": "Dismiss", dataset: { key: "dismiss" },
        onClick: () => { installHint.dismiss(); repaint(); },
      }, "Not now"),
    ));
  }
  return cards;
}

function savingsCard(savings) {
  if (!savings || savings.reason === "hosted") return null;
  let body;
  if (savings.model) {
    body = h("p", null,
      h("strong", null, `$${savings.dollars_saved.toFixed(2)} saved`),
      `, ${savings.kwh_saved.toFixed(1)} kWh of air conditioning avoided. `,
      h("span", { class: "muted" },
        "A rough figure: each time you were told to open the windows counts as one evening without air conditioning. It isn't measured in your house."));
  } else {
    body = h("p", { class: "muted" },
      "A rough estimate appears after about a day of readings.");
  }
  return h("section", { class: "card" },
    h("div", { class: "label", style: { marginBottom: "8px" } }, "Savings"),
    h("div", { class: "small" }, body));
}

export async function renderDashboard(root) {
  const shell = h("main", { class: "shell shell-wide" });
  const body = h("div", null, h("div", { class: "loading" }, h("div", { class: "spinner" }), "Checking the weather…"));
  const title = h("h1", null, "BreezeBot");
  const where = h("div", { class: "where" });
  mount(root, shell);
  mount(shell,
    h("header", { class: "app-header" },
      h("div", { class: "grow" }, title, where),
      h("a", { class: "icon-btn", href: "#/history", "aria-label": "History" }, icon("history")),
      h("a", { class: "icon-btn", href: "#/settings", "aria-label": "Settings" }, icon("settings")),
    ),
    body,
  );

  let stopped = false;
  let savings = null;
  let last = null;

  function paint(status, prefs) {
    title.replaceChildren(fmtWeekday(status.now, status.timezone), ", ",
      h("em", null, fmtTime(status.now, status.timezone)));
    where.textContent = status.location?.address || "";
    remount(body, h("div", { class: "dash" },
      h("div", { class: "dash-col" },
        statusPill(status),
        chipRow(status, prefs),
        headsUp(status),
        nudges(prefs, () => paint(status, prefs)),
      ),
      h("div", { class: "dash-col" },
        metrics(status, prefs, refresh),
        chartCard(status),
        savingsCard(savings),
      ),
    ));
  }

  async function refresh() {
    try {
      const [status, prefs] = await Promise.all([api.status(), loadPrefs(true)]);
      if (stopped) return;
      if (status.needs_onboarding) { location.hash = "#/welcome"; return; }
      last = status;
      paint(status, prefs);
    } catch (error) {
      if (stopped || error.status === 401) return;
      if (last) {
        toast("Couldn't refresh. Showing the last reading.", "error");
        return;
      }
      mount(body, h("div", { class: "notice error" }, icon("alert", 16),
        h("span", null, error.detail || "Couldn't load the dashboard."),
        h("button", { type: "button", class: "link-btn", onClick: refresh }, "Try again")));
    }
  }

  if (!isHosted()) {
    api.savings().then((result) => {
      savings = result;
      if (last && !stopped) paint(last, state.prefs);
    }).catch(() => {});
  }

  await refresh();
  const timer = setInterval(() => { if (!document.hidden) refresh(); }, REFRESH_MS);
  const onVisible = () => { if (!document.hidden) refresh(); };
  document.addEventListener("visibilitychange", onVisible);

  return () => {
    stopped = true;
    clearInterval(timer);
    document.removeEventListener("visibilitychange", onVisible);
  };
}
