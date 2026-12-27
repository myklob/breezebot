// A very small DOM builder. Text always goes in as text nodes, so nothing
// the server sends (addresses, reasons, names) can be interpreted as markup.

const SVG_NS = "http://www.w3.org/2000/svg";

function append(parent, child) {
  if (child === null || child === undefined || child === false) return;
  if (Array.isArray(child)) child.forEach((c) => append(parent, c));
  else parent.append(child instanceof Node ? child : String(child));
}

function setProps(el, props) {
  for (const [key, value] of Object.entries(props || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") el.setAttribute("class", value);
    else if (key === "dataset") Object.assign(el.dataset, value);
    else if (key === "style" && typeof value === "object") Object.assign(el.style, value);
    else if (key.startsWith("on") && typeof value === "function") {
      el.addEventListener(key.slice(2).toLowerCase(), value);
    } else if (key === "value" || key === "checked" || key === "disabled" || key === "selected") {
      el[key] = value;
      if (value === true) el.setAttribute(key, "");
    } else el.setAttribute(key, value === true ? "" : String(value));
  }
}

/** h("button", {class: "btn", onClick: fn}, "Label", child, [more]) */
export function h(tag, props, ...children) {
  const el = document.createElement(tag);
  setProps(el, props);
  append(el, children);
  return el;
}

/** Same as h(), for SVG elements. */
export function s(tag, props, ...children) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value !== null && value !== undefined && value !== false) el.setAttribute(key, String(value));
  }
  append(el, children);
  return el;
}

export function clear(el) {
  el.replaceChildren();
  return el;
}

export function mount(el, ...children) {
  clear(el);
  append(el, children);
  return el;
}

/**
 * mount(), for a part of the screen that is redrawn while someone may be
 * using it. Keyboard focus goes back to the control with the same `data-key`
 * (or to `focusKey`, if given) instead of falling to the top of the page.
 */
export function remount(el, children, focusKey = null) {
  const focused = el.contains(document.activeElement) ? document.activeElement.closest("[data-key]") : null;
  const key = focusKey ?? focused?.dataset.key;
  mount(el, children);
  if (key === undefined) return;
  for (const control of el.querySelectorAll("[data-key]")) {
    if (control.dataset.key === key) { control.focus({ preventScroll: true }); break; }
  }
}

/**
 * Say that a new screen is up: in the tab's title, and by moving focus to its
 * heading for people using a keyboard or a screen reader. Focus is left alone
 * if they have already moved on to something else.
 */
export function announceScreen(root, title, { focus = true } = {}) {
  document.title = title ? `${title} · BreezeBot` : "BreezeBot";
  const heading = root.querySelector("h1, .brand");
  if (!focus || !heading || (document.activeElement && document.activeElement !== document.body)) return;
  heading.setAttribute("tabindex", "-1");
  heading.focus({ preventScroll: true });
}

/** A switch: h-style element with role="switch". onChange gets the new value. */
export function toggle(checked, onChange, label, disabled = false) {
  const el = h("button", {
    type: "button",
    class: "toggle",
    role: "switch",
    "aria-checked": checked ? "true" : "false",
    "aria-label": label,
    dataset: { key: label },
    disabled,
  });
  el.addEventListener("click", () => {
    const next = el.getAttribute("aria-checked") !== "true";
    el.setAttribute("aria-checked", next ? "true" : "false");
    onChange(next, el);
  });
  return el;
}

export function setToggle(el, checked) {
  el.setAttribute("aria-checked", checked ? "true" : "false");
}

/** [-] 72°F [+] ; onChange gets the new number. */
export function stepper(value, { min, max, step = 1, unit = "°F", label }, onChange) {
  let current = value;
  const out = h("output", { "aria-live": "polite" });
  const paint = () => mount(out, formatStep(current, step), h("span", { class: "unit" }, unit));
  const bump = (delta) => {
    const next = Math.min(max, Math.max(min, Math.round((current + delta) / step) * step));
    if (next === current) return;
    current = next;
    paint();
    onChange(current);
  };
  paint();
  return h("span", { class: "stepper", role: "group", "aria-label": label },
    h("button", { type: "button", "aria-label": `Lower ${label}`, dataset: { key: `lower ${label}` }, onClick: () => bump(-step) }, "−"),
    out,
    h("button", { type: "button", "aria-label": `Raise ${label}`, dataset: { key: `raise ${label}` }, onClick: () => bump(step) }, "+"),
  );
}

function formatStep(value, step) {
  return Number.isInteger(step) ? String(Math.round(value)) : value.toFixed(1);
}

let toastZone = null;

export function toast(message, kind = "info", ms = 3500) {
  if (!toastZone) {
    toastZone = h("div", { class: "toast-zone", role: "status", "aria-live": "polite" });
    document.body.append(toastZone);
  }
  const el = h("div", { class: `toast ${kind === "error" ? "error" : ""}` }, message);
  toastZone.append(el);
  setTimeout(() => el.remove(), ms);
}

/** A confirm dialog. Resolves true when the person confirms. */
export function confirmDialog({ title, body, confirm, cancel = "Cancel", danger = false }) {
  return new Promise((resolve) => {
    const dialog = h("dialog", { class: "sheet" },
      h("h2", null, title),
      h("p", null, body),
      h("div", { class: "btn-row" },
        h("button", { type: "button", class: "btn btn-ghost", onClick: () => dialog.close("no") }, cancel),
        h("button", {
          type: "button",
          class: `btn ${danger ? "btn-danger" : "btn-primary"}`,
          onClick: () => dialog.close("yes"),
        }, confirm),
      ),
    );
    dialog.addEventListener("close", () => {
      resolve(dialog.returnValue === "yes");
      dialog.remove();
    });
    document.body.append(dialog);
    dialog.showModal();
  });
}
