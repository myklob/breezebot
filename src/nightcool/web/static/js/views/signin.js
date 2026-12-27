// The welcome screen for the hosted service: Google, Apple, or a magic link.
// Self-hosted copies never show this; they have no accounts.
import { api } from "../api.js";
import { h, mount, toast } from "../dom.js";
import { appleMark, icon } from "../icons.js";
import { pendingLink } from "../state.js";

const GOOGLE_SCRIPT = "https://accounts.google.com/gsi/client";
const APPLE_SCRIPT = "https://appleid.cdn-apple.com/appleauth/static/jsapi/appleid/1/en_US/appleid.auth.js";
const METHOD_NAMES = { google: "Google", apple: "Apple", magic_link: "an emailed link" };

const scripts = new Map();
function loadScript(src) {
  if (!scripts.has(src)) {
    scripts.set(src, new Promise((resolve, reject) => {
      const el = document.createElement("script");
      el.src = src;
      el.async = true;
      el.onload = resolve;
      el.onerror = () => { scripts.delete(src); reject(new Error("Couldn't load the sign-in service.")); };
      document.head.append(el);
    }));
  }
  return scripts.get(src);
}

export function welcomeArt() {
  const stars = [[30, 60, 2, 0], [55, 140, 1, 0.5], [25, 220, 2, 1], [75, 320, 1, 1.5], [100, 80, 1, 0.8], [45, 280, 2, 2.2]];
  return h("div", { class: "welcome-art", "aria-hidden": "true" },
    stars.map(([top, left, size, delay]) => h("div", {
      class: "star",
      style: { top: `${top}px`, left: `${left}px`, width: `${size}px`, height: `${size}px`, animationDelay: `${delay}s` },
    })),
    h("div", { class: "moon" }),
    [[30, 0, 0.4], [50, 1, 0.25], [70, 2, 0.15]].map(([bottom, delay, opacity]) => h("div", {
      class: "breeze-line", style: { bottom: `${bottom}px`, animationDelay: `${delay}s`, opacity },
    })),
  );
}

export function brandBlock() {
  return [
    h("div", { class: "brand" }, "Breeze", h("em", null, "Bot")),
    h("p", { class: "tagline" }, "The cool air is free.", h("br"), "Let's go get it."),
  ];
}

function randomNonce() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

/**
 * `notice` is an optional {kind, text} shown above the buttons, e.g. when a
 * magic link had expired. `onSignedIn` runs once a session exists.
 */
export function renderSignIn(root, { session, notice = null, onSignedIn }) {
  const auth = session.auth || {};
  const methods = auth.methods || [];
  const messages = h("div", { "aria-live": "polite" });
  const showNotice = (kind, text) => mount(messages, h("div", { class: `notice ${kind}` }, icon(kind === "ok" ? "check" : "info", 16), h("span", null, text)));
  if (notice) showNotice(notice.kind, notice.text);

  // Signing in with a new method when the email already has an account:
  // nothing is merged silently. We ask the person to sign in the old way,
  // then attach the new method.
  function handleFailure(error, method) {
    if (error.code === "link_required" && error.body?.link_token) {
      pendingLink.set({ token: error.body.link_token, method });
      const methods = error.body.existing_methods || [];
      const existing = methods.map((m) => METHOD_NAMES[m] || m).join(" or ");
      showNotice("warn",
        `You already have a BreezeBot account for ${error.body.email}. Sign in with ${existing} in the next 15 minutes and we'll connect ${METHOD_NAMES[method]} to it.` +
        (methods.includes("magic_link") ? " Open the link in this browser." : ""));
      return;
    }
    showNotice("error", error.detail || error.message || "Sign-in didn't work. Please try again.");
  }

  const buttons = [];

  if (methods.includes("google") && auth.google_client_id) {
    // Google only issues its sign-in token through its own button.
    const slot = h("div", { class: "google-slot" });
    buttons.push(slot);
    loadScript(GOOGLE_SCRIPT).then(() => {
      window.google.accounts.id.initialize({
        client_id: auth.google_client_id,
        callback: async ({ credential }) => {
          try {
            await api.auth.google(credential);
            onSignedIn();
          } catch (error) {
            handleFailure(error, "google");
          }
        },
      });
      window.google.accounts.id.renderButton(slot, {
        type: "standard", theme: "filled_black", size: "large", shape: "pill",
        text: "continue_with", logo_alignment: "left", width: Math.min(360, slot.clientWidth || 320),
      });
    }).catch((error) => {
      mount(slot, h("p", { class: "muted small" }, error.message));
    });
  }

  if (methods.includes("apple") && auth.apple_client_id) {
    const button = h("button", {
      type: "button", class: "btn",
      onClick: async () => {
        button.disabled = true;
        try {
          await loadScript(APPLE_SCRIPT);
          const nonce = randomNonce();
          window.AppleID.auth.init({
            clientId: auth.apple_client_id,
            scope: "name email",
            redirectURI: location.origin + location.pathname,
            usePopup: true,
            nonce,
          });
          const result = await window.AppleID.auth.signIn();
          const name = result.user?.name
            ? [result.user.name.firstName, result.user.name.lastName].filter(Boolean).join(" ")
            : undefined;
          await api.auth.apple({ id_token: result.authorization.id_token, nonce, name });
          onSignedIn();
        } catch (error) {
          // Closing Apple's window is a choice, not a failure.
          if (error?.error !== "popup_closed_by_user") handleFailure(error, "apple");
        } finally {
          button.disabled = false;
        }
      },
    }, appleMark(18), "Continue with Apple");
    buttons.push(button);
  }

  if (methods.includes("magic_link")) {
    const email = h("input", {
      class: "input", type: "email", name: "email", required: true,
      placeholder: "you@example.com", autocomplete: "email", inputmode: "email",
      "aria-label": "Email address",
    });
    const submit = h("button", { type: "submit", class: "btn btn-ghost" }, icon("mail", 18), "Email me a magic link");
    const form = h("form", {
      style: { display: "grid", gap: "10px" },
      onSubmit: async (event) => {
        event.preventDefault();
        const address = email.value.trim();
        if (!address) return;
        submit.disabled = true;
        try {
          const result = await api.auth.magicSend(address);
          mount(messages);   // An earlier error no longer applies.
          mount(form,
            h("div", { class: "notice ok" }, icon("mail", 16),
              h("span", null, `Check ${address} for a sign-in link. It works once and expires in 24 hours.`)),
            // Only a local development backend ever returns the link itself.
            result?.dev_link
              ? h("a", { class: "btn btn-small", href: result.dev_link }, "Development: open the link")
              : null,
            h("button", { type: "button", class: "link-btn small", onClick: () => renderSignIn(root, { session, onSignedIn }) },
              "Use a different address"),
          );
        } catch (error) {
          showNotice("error", error.detail || "Couldn't send the link. Please try again.");
          submit.disabled = false;
        }
      },
    }, email, submit);
    if (buttons.length) buttons.push(h("div", { class: "divider" }, "or"));
    buttons.push(form);
  }

  if (!buttons.length) {
    buttons.push(h("div", { class: "notice warn" }, icon("alert", 16),
      h("span", null, "No sign-in method is set up on this server yet. See docs/DEPLOY.md.")));
  }

  mount(root,
    h("main", { class: "stage" },
      welcomeArt(),
      brandBlock(),
      messages,
      buttons,
      h("p", { class: "footer-note" },
        "We keep your address, schedule and sign-in email so we can tell you when to open the windows. You can delete all of it in Settings. ",
        h("a", { href: "https://github.com/myklob/breezebot#readme", target: "_blank", rel: "noopener" },
          "Rather run it yourself? No account needed."),
      ),
    ),
  );
  if (pendingLink.get() && !notice) {
    // Reloading mid-link shouldn't lose the thread.
    showNotice("warn", "Sign in with the method you used before and we'll finish connecting the new one.");
  }
}

/** After a successful sign-in, attach any method that was waiting.
 *  Resolves true if one was attached. */
export async function finishPendingLink() {
  const pending = pendingLink.get();
  if (!pending) return false;
  pendingLink.clear();
  try {
    await api.auth.link(pending.token);
    toast(`${METHOD_NAMES[pending.method] ? `Sign-in with ${METHOD_NAMES[pending.method]}` : "The new sign-in method"} is now connected to your account.`, "info", 5000);
    return true;
  } catch (error) {
    toast(error.detail || "Couldn't connect the new sign-in method. Try again from the sign-in page.", "error", 7000);
    return false;
  }
}
