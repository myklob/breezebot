// What the dashboard says, and why. The backend makes the decision; this
// module only chooses the words for the headline and builds the row of
// "reasoning chips" underneath it from the same numbers the engine used.
import { compass, fmtNum, fmtTemp, fmtTime, humanizeTimes } from "./format.js";

// Close causes that are about the air itself rather than routine temperature.
const HAZARD_CAUSES = new Set(["air_quality", "humidity", "wind", "rain", "gusts"]);

const SOON_MS = 10 * 60 * 1000;

/** True when the decision is "open", but for an hour that hasn't started. */
export function opensLater(status) {
  const d = status.decision || {};
  if (d.action !== "open" || !d.open_at || !status.now) return false;
  return new Date(d.open_at).getTime() - new Date(status.now).getTime() > SOON_MS;
}

/** True once the windows should be open, as far as BreezeBot knows. After
 *  "open the windows at 10 PM" they are still shut until 10. */
export function windowsOpenNow(status) {
  const windows = status.windows_state || {};
  if (windows.last_action !== "open") return false;
  return !windows.opens_at || new Date(windows.opens_at).getTime() <= new Date(status.now).getTime();
}

/** The indoor temperature the advice is based on: {f, estimated}. A typed-in
 *  reading goes out of date, so BreezeBot works out where it has got to. */
export function indoorNow(status) {
  const { temperature_f: read, estimate_f: estimate } = status.indoor || {};
  const known = estimate !== null && estimate !== undefined;
  return { f: known ? estimate : read, estimated: known && Math.abs(estimate - read) >= 1 };
}

/**
 * The headline for the status pill.
 * Returns {tone, urgent, eyebrow, title, reason}; tone is one of
 * open | close | wait | quiet | problem.
 */
export function headline(status) {
  const d = status.decision || {};
  const windowsOpen = windowsOpenNow(status);
  const base = { reason: humanizeTimes(d.reason), urgent: false };

  if (d.action === "open") {
    if (windowsOpen) {
      return { ...base, tone: "open", eyebrow: "Windows open", title: "Leave the windows open" };
    }
    // The engine gives up to two hours' notice. If the cool air hasn't
    // arrived yet, say when, rather than "now".
    if (opensLater(status)) {
      return {
        ...base, tone: "open", eyebrow: "Coming up",
        title: `${d.title || "Open the windows"} at ${fmtTime(d.open_at, status.timezone)}`,
      };
    }
    return { ...base, tone: "open", urgent: true, eyebrow: "Action now", title: d.title || "Open the windows" };
  }

  if (d.action === "close") {
    if (windowsOpen) {
      return { ...base, tone: "close", urgent: true, eyebrow: "Action now", title: d.title || "Close the windows" };
    }
    return {
      ...base,
      tone: HAZARD_CAUSES.has(d.cause) ? "close" : "quiet",
      eyebrow: "Stay closed",
      title: "Keep the windows closed",
    };
  }

  switch (d.cause) {
    case "no_forecast":
      return { ...base, tone: "problem", eyebrow: "No forecast", title: "Can't see the weather" };
    case "not_yet":
      return {
        ...base,
        tone: "wait",
        eyebrow: "Later",
        title: d.open_at ? `Open at ${fmtTime(d.open_at, status.timezone)}` : "Not yet",
      };
    case "no_windows":
      return { ...base, tone: "quiet", eyebrow: "Setup", title: "Add a window" };
    case "windows_blocked":
      return { ...base, tone: "close", eyebrow: "Stay closed", title: "Keep the windows closed" };
    case "at_target":
      return { ...base, tone: "quiet", eyebrow: "All set", title: "Cool enough already" };
    default:
      return {
        ...base,
        tone: "quiet",
        eyebrow: windowsOpen ? "Windows open" : "All set",
        title: "Nothing to do right now",
      };
  }
}

/**
 * Titles for the history list, one per event, in the order given (newest
 * first, as the API returns them).
 *
 * The backend records every change in its advice, including "close" while
 * the windows are already shut (it warmed up outside at 2 pm). Shown as
 * "Close the windows" that reads like an instruction nobody was given, so
 * those are worded "Keep the windows closed". Whether the windows were open
 * is worked out from the messages that were actually sent.
 */
export function historyTitles(events) {
  const titles = new Array(events.length);
  let open = false;
  for (let i = events.length - 1; i >= 0; i -= 1) {
    const event = events[i];
    let title = humanizeTimes(event.title) || event.action;
    if (event.action === "close" && !event.notified && !open) title = "Keep the windows closed";
    if (event.notified && event.action === "open") open = true;
    // A close that names windows shuts only those; the rest stay open.
    if (event.notified && event.action === "close" && !(event.windows || []).length) open = false;
    titles[i] = title;
  }
  return titles;
}

/** True when `deg` lies in the sector [from, to], which may wrap past north. */
export function inSector(deg, sector) {
  if (deg === null || deg === undefined || !sector) return false;
  const [from, to] = sector;
  return from <= to ? deg >= from && deg <= to : deg >= from || deg <= to;
}

/**
 * The reasoning chips: one per condition the engine looks at.
 * Each is {label, state, detail}; state is ok | bad | info. Gates that are
 * switched off still show their reading, as plain information.
 */
export function reasoningChips(status, prefs) {
  const out = status.outdoor;
  const chips = [];
  if (!out) return chips;

  const { f: indoor, estimated } = indoorNow(status);
  const p = prefs?.prefs || {};
  const warnings = prefs?.warnings || {};
  const gating = prefs?.gating || {};
  const target = status.target_f ?? status.today?.target_f;
  const windowsOpen = windowsOpenNow(status);

  if (indoor !== null && indoor !== undefined) {
    // Once the windows are open the engine only asks that outside stays
    // cooler than inside; before that it wants a real margin.
    const margin = windowsOpen ? 0 : p.hysteresis_f ?? 0;
    // When the advice is about an hour that's still ahead, compare against
    // that hour's forecast: it's the number the engine used.
    let outsideTemp = out.temp_f;
    let when = "";
    if (opensLater(status)) {
      const opening = new Date(status.decision.open_at).getTime();
      const hour = (status.forecast || []).find((f) => new Date(f.ts).getTime() === opening);
      if (hour) {
        outsideTemp = hour.temp_f;
        when = ` at ${fmtTime(hour.ts, status.timezone)}`;
      }
    }
    const cooler = outsideTemp < indoor - margin;
    chips.push({
      label: `${fmtNum(outsideTemp)}° outside${when}, ${estimated ? `about ${fmtNum(indoor)}` : fmtTemp(indoor)}° inside`,
      state: cooler ? "ok" : "bad",
      detail: cooler
        ? "Outside is cooler than inside by enough to be worth it."
        : `Outside needs to be ${margin ? `at least ${fmtNum(margin, 1)}° ` : ""}cooler than inside.`,
    });
    if (target !== null && target !== undefined) {
      chips.push({
        label: indoor > target ? `${fmtTemp(indoor - target)}° above target` : `At your ${fmtNum(target)}° target`,
        state: indoor > target ? "info" : "ok",
        detail: `The target is ${fmtNum(target)}°F.`,
      });
    }
  }

  if (p.min_tolerable_outdoor_f !== undefined && out.temp_f < p.min_tolerable_outdoor_f) {
    chips.push({
      label: `Too cold out (under ${fmtNum(p.min_tolerable_outdoor_f)}°)`,
      state: "bad",
      detail: "Colder than the lowest outdoor temperature you're willing to let in.",
    });
  }

  if (out.dew_point_f !== null && out.dew_point_f !== undefined) {
    const limit = gating.max_dew_point_f;
    const gated = limit !== null && limit !== undefined;
    chips.push({
      label: `Dew point ${fmtNum(out.dew_point_f)}°`,
      state: gated ? (out.dew_point_f > limit ? "bad" : "ok") : "info",
      detail: gated ? `Your humid-air limit is ${fmtNum(limit)}°F.` : "Humid-air check is off.",
    });
  }

  if (out.aqi !== null && out.aqi !== undefined) {
    const limit = gating.max_aqi;
    const gated = limit !== null && limit !== undefined;
    chips.push({
      label: `AQI ${fmtNum(out.aqi)}`,
      state: gated ? (out.aqi > limit ? "bad" : "ok") : "info",
      detail: gated ? `Your air-quality limit is ${fmtNum(limit)}.` : "Air-quality check is off.",
    });
  }

  if (warnings.warn_on_rain) {
    const wet = out.rain_pct > warnings.max_rain_chance_pct;
    chips.push({
      label: `Rain ${fmtNum(out.rain_pct)}%`,
      state: wet ? "bad" : "ok",
      detail: `Exposed windows stay shut above ${fmtNum(warnings.max_rain_chance_pct)}%.`,
    });
  }

  if (warnings.warn_on_gusts) {
    const gust = out.gust_mph ?? out.wind_mph;
    const gusty = gust > warnings.max_gust_mph;
    chips.push({
      label: `Gusts ${fmtNum(gust)} mph`,
      state: gusty ? "bad" : "ok",
      detail: `Windows that can't be secured stay shut above ${fmtNum(warnings.max_gust_mph)} mph.`,
    });
  }

  if (warnings.bad_wind_sector_deg) {
    const bad = inSector(out.wind_dir_deg, warnings.bad_wind_sector_deg);
    const from = compass(out.wind_dir_deg);
    chips.push({
      label: from ? `Wind from ${from}` : out.wind_mph ? "Variable wind" : "No wind",
      state: bad ? "bad" : "ok",
      detail: bad ? "That's the direction you asked to avoid." : "Not from the direction you asked to avoid.",
    });
  } else if (out.wind_mph !== null && out.wind_mph !== undefined) {
    chips.push({
      label: `Wind ${fmtNum(out.wind_mph)} mph ${compass(out.wind_dir_deg)}`.trim(),
      state: "info",
      detail: "Current wind.",
    });
  }

  return chips;
}
