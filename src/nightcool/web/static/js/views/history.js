// The last 30 days: how often the windows did the air conditioner's job.
import { api } from "../api.js";
import { h, mount } from "../dom.js";
import { dayKey, fmtDate, fmtNum, fmtTime, humanizeTimes } from "../format.js";
import { historyTitles } from "../gates.js";
import { icon } from "../icons.js";

const DAYS = 30;

function tile(label, value, unit) {
  return h("div", { class: "metric" },
    h("div", { class: "label metric-label" }, label),
    h("div", { class: "metric-val" }, value, h("span", { class: "unit" }, unit)));
}

function eventRow(event, title, timeZone) {
  const temps = [
    event.outdoor_f !== null && event.outdoor_f !== undefined ? `${fmtNum(event.outdoor_f)}° out` : null,
    event.indoor_f !== null && event.indoor_f !== undefined ? `${fmtNum(event.indoor_f)}° in` : null,
  ].filter(Boolean).join(", ");
  const quiet = event.action === "close" && title === "Keep the windows closed";
  return h("li", { class: `event ${quiet ? "wait_until" : event.action}` },
    h("span", { class: "dot", "aria-hidden": "true" }),
    h("div", { class: "body" },
      h("div", { class: "title" }, title),
      h("div", { class: "reason" }, humanizeTimes(event.reason)),
      h("div", { class: "when" },
        [fmtTime(event.ts, timeZone), temps, event.notified ? "notified" : null].filter(Boolean).join(" · ")),
    ),
  );
}

export async function renderHistory(root) {
  const body = h("div", null, h("div", { class: "loading" }, h("div", { class: "spinner" })));
  mount(root, h("main", { class: "shell" },
    h("header", { class: "app-header" },
      h("a", { class: "icon-btn", href: "#/", "aria-label": "Back to the dashboard" }, icon("back", 16)),
      h("div", { class: "grow" }, h("h1", null, "History")),
    ),
    body,
  ));

  let data;
  let timeZone;
  try {
    const [history, status] = await Promise.all([api.history(DAYS), api.status().catch(() => null)]);
    data = history;
    timeZone = status?.timezone;
  } catch (error) {
    mount(body, h("div", { class: "notice error" }, icon("alert", 16), h("span", null, error.detail || "Couldn't load your history.")));
    return;
  }

  const summary = data.summary || {};
  const events = data.events || [];
  const titles = historyTitles(events);
  const groups = new Map();
  events.forEach((event, i) => {
    const key = dayKey(event.ts, timeZone);
    if (!groups.has(key)) groups.set(key, { label: fmtDate(event.ts, timeZone), events: [] });
    groups.get(key).events.push({ event, title: titles[i] });
  });

  mount(body,
    h("p", { class: "subtitle" }, `The last ${data.days} days.`),
    h("div", { class: "stat-row" },
      tile("Nights cooled", fmtNum(summary.nights_with_cooling ?? 0), ""),
      tile("Windows open", fmtNum(summary.open_hours ?? 0), "hrs"),
      tile("Alerts sent", fmtNum((summary.open_notifications ?? 0) + (summary.close_notifications ?? 0)), ""),
    ),
    groups.size
      ? [...groups.values()].map((group) => h("section", null,
          h("h2", { class: "label event-day" }, group.label),
          h("ul", { style: { listStyle: "none", padding: 0 } }, group.events.map((e) => eventRow(e.event, e.title, timeZone)))))
      : h("div", { class: "empty" },
          h("p", null, "Nothing yet."),
          h("p", { class: "small muted" }, "Each time BreezeBot's advice changes, it's recorded here.")),
  );
}
