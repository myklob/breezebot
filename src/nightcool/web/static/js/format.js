// Turning numbers and timestamps into words. Times are always shown on the
// house's clock, not the browser's, so a phone in another time zone agrees
// with the notification text.

export const DAYS = [
  ["mon", "Mon", "Monday"], ["tue", "Tue", "Tuesday"], ["wed", "Wed", "Wednesday"],
  ["thu", "Thu", "Thursday"], ["fri", "Fri", "Friday"], ["sat", "Sat", "Saturday"],
  ["sun", "Sun", "Sunday"],
];

function formatter(options, timeZone) {
  try {
    return new Intl.DateTimeFormat("en-US", { ...options, timeZone: timeZone || undefined });
  } catch {
    return new Intl.DateTimeFormat("en-US", options);
  }
}

/** "9:14 PM" */
export function fmtTime(iso, timeZone) {
  if (!iso) return "";
  return formatter({ hour: "numeric", minute: "2-digit" }, timeZone).format(new Date(iso));
}

/** "Tuesday" */
export function fmtWeekday(iso, timeZone) {
  return formatter({ weekday: "long" }, timeZone).format(new Date(iso));
}

/** "Tue, Jul 14" */
export function fmtDate(iso, timeZone) {
  return formatter({ weekday: "short", month: "short", day: "numeric" }, timeZone).format(new Date(iso));
}

/** A local calendar-day key, for grouping events. */
export function dayKey(iso, timeZone) {
  return formatter({ year: "numeric", month: "2-digit", day: "2-digit" }, timeZone).format(new Date(iso));
}

/** "9p", "12a" — for the chart axis. */
export function fmtHourShort(iso, timeZone) {
  const parts = formatter({ hour: "numeric", hour12: true }, timeZone).formatToParts(new Date(iso));
  const hour = parts.find((p) => p.type === "hour")?.value ?? "";
  const period = (parts.find((p) => p.type === "dayPeriod")?.value ?? "").toLowerCase().charAt(0);
  return `${hour}${period}`;
}

/** "07:30" → "7:30 AM" */
export function fmtClock(hhmm) {
  if (!hhmm) return "";
  const [h, m] = hhmm.split(":").map(Number);
  const period = h < 12 ? "AM" : "PM";
  const hour = h % 12 === 0 ? 12 : h % 12;
  return `${hour}:${String(m).padStart(2, "0")} ${period}`;
}

/** 64.4 → "64" ; null → "–" */
export function fmtNum(value, digits = 0) {
  if (value === null || value === undefined || Number.isNaN(value)) return "–";
  return Number(value).toFixed(digits);
}

/** 76 → "76", 76.5 → "76.5": keep the half degree someone typed in. */
export function fmtTemp(value) {
  if (value === null || value === undefined || Number.isNaN(value)) return "–";
  const rounded = Math.round(Number(value) * 2) / 2;
  return Number.isInteger(rounded) ? String(rounded) : rounded.toFixed(1);
}

/**
 * The engine writes clock times as 24-hour "22:00" (the same text goes into
 * notifications). On screen we show them the way the rest of the app does.
 */
export function humanizeTimes(text) {
  return String(text || "").replace(/\b([01]?\d|2[0-3]):([0-5]\d)\b/g, (_, h, m) => fmtClock(`${h}:${m}`));
}

const COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"];

/** 290 → "WNW" */
export function compass(deg) {
  if (deg === null || deg === undefined) return "";
  return COMPASS[Math.round((((deg % 360) + 360) % 360) / 22.5) % 16];
}

/** "3 minutes ago", "2 hours ago", "yesterday" */
export function ago(iso, now = Date.now()) {
  if (!iso) return "";
  const minutes = Math.max(0, Math.round((now - new Date(iso).getTime()) / 60000));
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours} hr ago`;
  const days = Math.round(hours / 24);
  return days === 1 ? "yesterday" : `${days} days ago`;
}

/** How muggy a dew point feels. */
export function dewPointFeel(f) {
  if (f === null || f === undefined) return { text: "no reading", tone: "" };
  if (f < 55) return { text: "dry", tone: "ok" };
  if (f < 60) return { text: "comfortable", tone: "ok" };
  if (f < 65) return { text: "a little sticky", tone: "warn" };
  if (f < 70) return { text: "muggy", tone: "warn" };
  return { text: "oppressive", tone: "bad" };
}

export function aqiFeel(category) {
  const tones = {
    "good": "ok",
    "moderate": "warn",
    "unhealthy for sensitive groups": "warn",
    "unhealthy": "bad",
    "very unhealthy": "bad",
    "hazardous": "bad",
  };
  const text = String(category || "").replace(/_/g, " ");
  return { text: text || "no reading", tone: tones[text] || "" };
}
