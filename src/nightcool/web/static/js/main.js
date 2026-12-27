// Start-up and routing. Screens are addressed by hash (#/settings/warnings)
// so any static file server can host the app.
import { api, setUnauthorizedHandler } from "./api.js";
import { announceScreen, confirmDialog, h, mount, toast } from "./dom.js";
import { flushSaves } from "./prefs.js";
import { currentSubscription, forgetSubscription, registerServiceWorker } from "./push.js";
import { isHosted, lastAccount, onboardingProgress, pendingLink, state } from "./state.js";
import { renderDashboard } from "./views/dashboard.js";
import { renderHistory } from "./views/history.js";
import { renderOnboarding } from "./views/onboarding.js";
import { renderSettings } from "./views/settings.js";
import { finishPendingLink, renderSignIn } from "./views/signin.js";

const TITLES = { settings: "Settings", history: "History" };

const root = document.getElementById("app");
let cleanup = null;
let routeToken = 0;
let started = false;     // Whether a first screen has been shown.
let magicToken = null;   // From an emailed sign-in link, until it's used.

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
  flushSaves();
  if (typeof cleanup === "function") {
    try { cleanup(); } catch (error) { console.error(error); }
  }
  cleanup = null;
}

function signedOut(notice = null) {
  routeToken += 1;   // A screen still loading mustn't draw over this one.
  leave();
  state.session = { ...(state.session || {}), authenticated: false, user: null };
  state.prefs = null;
  renderSignIn(root, { session: state.session, notice, onSignedIn: () => boot() });
  announceScreen(root, "Sign in", { focus: started });
  started = true;
}

/** Clear this browser of what belongs to the account last signed in to here:
 *  how far setup had got, and the alerts for that household. */
async function forgetAccount() {
  onboardingProgress.clear();
  await forgetSubscription();
}

/** Someone may have signed in where somebody else was: with a link, or after
 *  the other person's session ran out. */
async function noticeNewAccount() {
  const { id } = state.session.user;
  const last = lastAccount.get();
  if (last !== null && last !== id) await forgetAccount();
  lastAccount.set(id);
}

/** Signed out, or deleted the account: start again from the front door, not
 *  from whichever settings page the last person was on. */
async function leaveAccount() {
  pendingLink.clear();
  await forgetAccount();
  history.replaceState(null, "", location.pathname + location.search);
  await boot();
}

async function signOut() {
  try {
    await api.auth.logout((await currentSubscription())?.endpoint);
  } catch (error) {
    toast(`You're still signed in. ${error.detail || "Please try again."}`, "error", 6000);
    return;
  }
  await leaveAccount();
}

async function route() {
  const token = ++routeToken;
  leave();
  if (!state.session) return;
  if (isHosted() && !state.session.authenticated) { signedOut(); return; }

  const parts = location.hash.replace(/^#\/?/, "").split("/").filter(Boolean);
  const inSetup = state.session.needs_onboarding || onboardingProgress.get() !== null;
  const welcome = parts[0] === "welcome" || inSetup;
  // Screens that load something before they draw check this first, so that on
  // a slow connection a late one can't cover the screen opened after it.
  const isCurrent = () => token === routeToken;
  // They wait for a save that is still on its way, too. Don't leave the old
  // screen up as if nothing had been pressed.
  const before = root.firstElementChild;
  const slow = setTimeout(() => {
    if (isCurrent() && root.firstElementChild === before) loading();
  }, 300);
  let result;
  try {
    if (welcome) {
      result = await renderOnboarding(root, { isCurrent, signOut });
    } else if (parts[0] === "settings") {
      result = await renderSettings(root, parts[1], { isCurrent, signOut, onSignedOut: leaveAccount });
    } else if (parts[0] === "history") {
      result = await renderHistory(root);
    } else {
      result = await renderDashboard(root);
    }
  } catch (error) {
    if (error.status === 401) return;   // The sign-in screen is already on its way.
    console.error(error);
    if (isCurrent()) fatal(error.detail || "Something went wrong loading this page.");
    return;
  } finally {
    clearTimeout(slow);
  }
  // If the person navigated again while this screen was loading, it has
  // already been replaced; just tidy up after it.
  if (!isCurrent()) {
    if (typeof result === "function") result();
    return;
  }
  cleanup = result;
  announceScreen(root, welcome ? "Setup" : TITLES[parts[0]], { focus: started });
  started = true;
  window.scrollTo(0, 0);
}

/** An emailed link opens the app at ?magic_token=…. Take the token out of
 *  the address bar (and history) before anything else. */
function takeMagicToken() {
  const url = new URL(location.href);
  const token = url.searchParams.get("magic_token");
  if (!token) return;
  magicToken = token;
  url.searchParams.delete("magic_token");
  history.replaceState(null, "", url.pathname + url.search + url.hash);
}

/**
 * Trade the token for a session. The link may be someone else's, passed on
 * by mistake or on purpose, so it never replaces an account that is already
 * signed in without asking, and it says whose account was opened.
 * Returns a notice to show if that didn't work.
 */
async function useMagicToken() {
  const token = magicToken;
  magicToken = null;
  const current = state.session.authenticated ? state.session.user?.email : null;
  if (current) {
    const sure = await confirmDialog({
      title: "Use this sign-in link?",
      body: `You're signed in as ${current}. The link signs you out and opens the account it was sent to.`,
      confirm: "Use the link", cancel: "Don't use it",
    });
    if (!sure) return null;
  }
  try {
    await api.auth.magicVerify(token);
  } catch (error) {
    return { kind: "error", text: error.detail || "That sign-in link didn't work. Ask for a new one." };
  }
  state.session = await api.session();
  if (state.session.authenticated) toast(`Signed in as ${state.session.user.email}.`, "info", 5000);
  return null;
}

async function boot() {
  leave();
  loading();
  takeMagicToken();
  let linkNotice = null;
  try {
    state.session = await api.session();
    if (magicToken && isHosted()) linkNotice = await useMagicToken();
  } catch (error) {
    fatal(error.detail || "Can't reach BreezeBot.");
    return;
  }
  state.prefs = null;
  if (isHosted() && !state.session.authenticated) {
    signedOut(linkNotice);
    return;
  }
  if (isHosted()) await noticeNewAccount();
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
