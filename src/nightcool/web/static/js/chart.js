// The 24-hour strip: projected indoor temperature against the outdoor
// forecast, with the hours the windows should be open shaded behind.
import { h, s } from "./dom.js";
import { fmtHourShort, fmtNum } from "./format.js";

const W = 360;
const H = 120;
const PAD_TOP = 8;
const PAD_BOTTOM = 8;

export function timelineChart(timeline, { timeZone, target } = {}) {
  const points = (timeline || []).slice(0, 25);
  if (points.length < 2) {
    return h("p", { class: "muted small" }, "The chart appears once there is a forecast.");
  }

  const temps = points.flatMap((p) => [p.indoor_f, p.outdoor_f]);
  if (target !== null && target !== undefined) temps.push(target);
  let lo = Math.floor(Math.min(...temps) - 1);
  let hi = Math.ceil(Math.max(...temps) + 1);
  if (hi - lo < 6) { hi += 3; lo -= 3; }

  const x = (i) => (i / (points.length - 1)) * W;
  const y = (t) => PAD_TOP + (1 - (t - lo) / (hi - lo)) * (H - PAD_TOP - PAD_BOTTOM);
  const line = (key) => points.map((p, i) => `${x(i).toFixed(1)},${y(p[key]).toFixed(1)}`).join(" ");

  const svg = s("svg", { viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: "none", role: "img" });
  svg.append(s("title", null, describe(points, timeZone)));

  // Shade each hour by whether the windows are open during it.
  const half = W / (points.length - 1) / 2;
  let start = 0;
  for (let i = 1; i <= points.length; i++) {
    if (i === points.length || points[i].windows_open !== points[start].windows_open) {
      const from = Math.max(0, x(start) - half);
      const to = Math.min(W, x(i - 1) + half);
      svg.append(s("rect", {
        x: from.toFixed(1), y: 0, width: (to - from).toFixed(1), height: H,
        fill: points[start].windows_open ? "rgba(142,213,168,0.13)" : "rgba(232,148,106,0.05)",
      }));
      start = i;
    }
  }

  if (target !== null && target !== undefined) {
    svg.append(s("line", {
      x1: 0, x2: W, y1: y(target).toFixed(1), y2: y(target).toFixed(1),
      stroke: "#6b819c", "stroke-width": 1, "stroke-dasharray": "2 4", "vector-effect": "non-scaling-stroke",
    }));
  }
  svg.append(s("polyline", {
    points: line("outdoor_f"), fill: "none", stroke: "#7ab8e0", "stroke-width": 2,
    "stroke-dasharray": "4 3", "stroke-linejoin": "round", "vector-effect": "non-scaling-stroke",
  }));
  svg.append(s("polyline", {
    points: line("indoor_f"), fill: "none", stroke: "#f4c47a", "stroke-width": 2,
    "stroke-linejoin": "round", "stroke-linecap": "round", "vector-effect": "non-scaling-stroke",
  }));

  // Label every third hour so the axis stays readable on a phone.
  const hours = h("div", { class: "strip-hours", "aria-hidden": "true" });
  for (let i = 0; i < points.length; i += 3) hours.append(h("span", null, fmtHourShort(points[i].ts, timeZone)));

  const scale = h("div", { class: "strip-scale", "aria-hidden": "true" },
    h("span", null, `${fmtNum(hi)}°`), h("span", null, `${fmtNum(lo)}°`));

  return h("div", null, h("div", { class: "strip-chart" }, svg, scale), hours);
}

function describe(points, timeZone) {
  const open = points.filter((p) => p.windows_open);
  const coolest = points.reduce((a, b) => (b.outdoor_f < a.outdoor_f ? b : a));
  const last = points[points.length - 1];
  const parts = [
    `Next ${points.length - 1} hours.`,
    `Coolest outside: ${fmtNum(coolest.outdoor_f)}°F around ${fmtHourShort(coolest.ts, timeZone)}.`,
    `Indoor projected to reach ${fmtNum(last.indoor_f)}°F.`,
  ];
  parts.push(open.length
    ? `Windows open for about ${open.length} of those hours, starting ${fmtHourShort(open[0].ts, timeZone)}.`
    : "No hours with the windows open.");
  return parts.join(" ");
}
