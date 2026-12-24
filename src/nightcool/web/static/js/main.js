// Start-up and routing. Screens are addressed by hash (#/settings/warnings)
// so any static file server can host the app.
import { api, setUnauthorizedHandler } from "./api.js";
import { h, mount, toast } from "./dom.js";
import { registerServiceWorker } from "./push.js";
import { isHosted, onboardingProgress, state } from "./state.js";
import { renderDashboard } from "./views/dashboard.js";
import { renderHistory } from "./views/history.js";
import { renderOnboarding } from "./views/onboarding.js";
import { renderSettings } from "./views/settings.js";
import { finishPendingLink, renderSignIn } from "./views/signin.js";

const root = document.getElementById("app");
let cleanup = null;
let routeToken = 0;

function loading(text = "") {
  mount(root, h("div", { class: "loading" }, h("div", { class: "spinner" }), text));
}

function fatal(message) {
  mount(root, h("main", { class: "stage" },
    h("div", { style: { margin: "auto 0" } },
      h("div", { class: "brand" }, "Breeze", h("em", null, "Bot")),
      h("div", { class: "notice error" }, h("span", null, message)),
      h("button", { type: "button", class: "btn", onClick: () => boot() }, "Try again"),
    )));
}

function leave() {
  if (typeof cleanup === "function") {
    try { cleanup(); } catch (error) { console.error(error); }
  }
  cleanup = null;
}

function signedOut(notice = null) {
  leave();
  state.session = { ...(state.session || {}), authenticated: false, user: null };
  state.prefs = null;
  renderSignIn(root, { session: state.session, notice, onSignedIn: () => boot() });
}

/** Signing out or deleting the account: start again from the front door,
 *  not from whichever settings page the last person was on. */
function leaveAccount() {
  history.replaceState(null, "", location.pathname + location.search);
  boot();
}

async function route() {
  const token = ++routeToken;
  leave();
  if (!state.session) return;
  if (isHosted() && !state.session.authenticated) { signedOut(); return; }

  const parts = location.hash.replace(/^#\/?/, "").split("/").filter(Boolean);
  const inSetup = state.session.needs_onboarding || onboardingProgress.get() !== null;
  let result;
  try {
    if (parts[0] === "welcome" || inSetup) {
      result = await renderOnboarding(root);
    } else if (parts[0] === "settings") {
      result = await renderSettings(root, parts[1], { onSignedOut: leaveAccount });
    } else if (parts[0] === "history") {
      result = await renderHistory(root);
    } else {
      result = await renderDashboard(root);
    }
  } catch (error) {
    if (error.status === 401) return;   // The sign-in screen is already on its way.
    console.error(error);
    if (token === routeToken) fatal(error.detail || "Something went wrong loading this page.");
    return;
  }
  // If the person navigated again while this screen was loading, it has
  // already been replaced; just tidy up after it.
  if (token === routeToken) cleanup = result;
  else if (typeof result === "function") result();
  window.scrollTo(0, 0);
}

/** A magic link lands here as ?magic_token=…; trade it for a session. */
async function consumeMagicLink() {
  const url = new URL(location.href);
  const token = url.searchParams.get("magic_token");
  if (!token) return null;
  // Take the token out of the address bar (and history) before anything else.
  url.searchParams.delete("magic_token");
  history.replaceState(null, "", url.pathname + url.search + url.hash);
  try {
    await api.auth.magicVerify(token);
    return null;
  } catch (error) {
    return { kind: "error", text: error.detail || "That sign-in link didn't work. Ask for a new one." };
  }
}

async function boot() {
  leave();
  loading();
  const linkNotice = await consumeMagicLink();
  try {
    state.session = await api.session();
  } catch (error) {
    fatal(error.detail || "Can't reach BreezeBot.");
    return;
  }
  state.prefs = null;
  if (isHosted() && !state.session.authenticated) {
    signedOut(linkNotice);
    return;
  }
  if (linkNotice) toast(linkNotice.text, "error", 6000);
  if (isHosted() && (await finishPendingLink())) {
    // The account now has one more way to sign in; show it.
    try { state.session = await api.session(); } catch { /* the old copy will do */ }
  }
  await route();
}

setUnauthorizedHandler(() => {
  if (state.session?.authenticated === false) return;
  signedOut({ kind: "warn", text: "You've been signed out. Sign in again to carry on." });
});

window.addEventListener("hashchange", route);
registerServiceWorker();
boot();
