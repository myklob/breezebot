/**
 * Notification channels on the hosted service: browser push, ntfy, and
 * email to the account's own address.
 *
 * As in `src/nightcool/notifiers`, a notification counts as delivered if
 * any chosen channel takes it; a channel that fails is reported and the
 * others still get their turn.
 */
import type { Ctx } from "./context";
import { b64urlEncode, utf8 } from "./crypto";
import { listPushSubscriptions } from "./db";
import { EmailError, sendEmail } from "./email";
import { vapidKeys } from "./env";
import { assertPublicHttpsUrl, BudgetExceeded, describeFetchError } from "./http";
import type { Service, StoredNotifications } from "./preferences";
import { sendWebPush, type PushTarget } from "./webpush";

export interface SendResult {
  /** Channels that took the message. Empty means nobody was told. */
  delivered: Service[];
  /** One line per channel that failed, safe to show the user. */
  problems: string[];
  /** Push endpoints the push service says no longer exist. */
  goneEndpoints: string[];
  /** Browsers and channels not tried because the run was out of requests. */
  skipped: number;
}

/** A channel could not deliver. `message` is safe to show and to log. */
class ChannelError extends Error {}

/**
 * HTTP header values have to be plain ASCII here. ntfy reads RFC 2047
 * encoded words for anything else. Control characters go first: a window
 * can be named anything, and its name ends up in the title.
 */
export function headerSafe(text: string): string {
  const clean = text.replace(/[\u0000-\u001f\u007f]+/g, " ").trim();
  if (/^[\x20-\x7e]*$/.test(clean)) return clean;
  // btoa wants bytes-as-characters; go by way of base64url and undo the alphabet.
  const base64 = b64urlEncode(utf8(clean)).replace(/-/g, "+").replace(/_/g, "/");
  return `=?UTF-8?B?${base64}${"=".repeat((4 - (base64.length % 4)) % 4)}?=`;
}

async function sendNtfy(ctx: Ctx, notifications: StoredNotifications, title: string, body: string): Promise<void> {
  if (!notifications.ntfy_topic) throw new ChannelError("no ntfy topic is set");
  let server: URL;
  try {
    // Checked when it was saved, and again here: this is the one place
    // the Worker sends something to a host a user typed in.
    server = assertPublicHttpsUrl(notifications.ntfy_server, "ntfy server", 200);
  } catch {
    throw new ChannelError("the ntfy server address is not allowed");
  }
  let response: Response;
  try {
    // ctx.fetch does not follow redirects, so the server can't pass the
    // request on to somewhere that wasn't checked.
    response = await ctx.fetch(`${server.origin}/${encodeURIComponent(notifications.ntfy_topic)}`, {
      method: "POST",
      headers: { Title: headerSafe(title), Tags: "house", "Content-Type": "text/plain; charset=utf-8" },
      body,
    });
  } catch (error) {
    if (error instanceof BudgetExceeded) throw error;
    throw new ChannelError(`the ntfy server could not be reached (${describeFetchError(error)})`);
  }
  await response.body?.cancel();
  if (!response.ok) throw new ChannelError(`the ntfy server returned HTTP ${response.status}`);
}

async function sendPush(
  ctx: Ctx,
  targets: PushTarget[],
  title: string,
  body: string,
  nowEpoch: number,
  result: SendResult,
): Promise<void> {
  const vapid = vapidKeys(ctx.env);
  if (vapid === null) throw new ChannelError("web push is not set up on this server");
  if (targets.length === 0) {
    throw new ChannelError("no browser has subscribed to push yet (open the app and enable notifications)");
  }
  // `tag` makes a newer message replace an older one on the device; `url`
  // is what tapping it opens.
  const payload = JSON.stringify({ title, body, tag: "breezebot", url: "/" });
  let delivered = 0;
  let skipped = 0;
  for (const target of targets) {
    try {
      const status = await sendWebPush(ctx.fetch, target, payload, vapid, nowEpoch);
      if (status >= 200 && status < 300) delivered += 1;
      else if (status === 404 || status === 410) result.goneEndpoints.push(target.endpoint);
      else console.warn(`web push: push service returned HTTP ${status}`);
    } catch (error) {
      // One bad subscription must not stop the rest.
      if (error instanceof BudgetExceeded) skipped += 1;
      else console.warn(`web push: ${describeFetchError(error)}`);
    }
  }
  if (delivered === 0) {
    if (skipped > 0) throw new BudgetExceeded();
    throw new ChannelError("web push could not be delivered to any subscribed browser");
  }
  result.skipped += skipped;
}

/**
 * Send one notification through every channel the user chose.
 *
 * Never throws for a channel failing: read `delivered`. The one exception
 * is BudgetExceeded, thrown when nothing went out and the reason was that
 * this run had no outbound requests left, so the caller can leave the
 * user for the next run instead of treating it as a dead channel.
 *
 * With `canWait`, it is thrown before anything is sent if there aren't
 * enough requests left for every device and channel. Telling the laptop
 * now would count as having told the household, and the phone would never
 * hear about it.
 */
export async function sendNotification(
  ctx: Ctx,
  user: { id: string; email: string },
  notifications: StoredNotifications,
  title: string,
  body: string,
  nowEpoch: number,
  canWait = false,
): Promise<SendResult> {
  const targets = notifications.services.includes("web_push")
    ? await listPushSubscriptions(ctx.env.DB, user.id)
    : [];
  const needed = targets.length + notifications.services.filter((service) => service !== "web_push").length;
  if (canWait && needed > ctx.budget.remaining) throw new BudgetExceeded();

  const result: SendResult = { delivered: [], problems: [], goneEndpoints: [], skipped: 0 };
  let outOfBudget = false;
  for (const service of notifications.services) {
    try {
      if (service === "web_push") await sendPush(ctx, targets, title, body, nowEpoch, result);
      else if (service === "ntfy") await sendNtfy(ctx, notifications, title, body);
      else if (service === "email") await sendEmail(ctx, { to: user.email, subject: title, text: `${body}\n` });
      else continue;
      result.delivered.push(service);
    } catch (error) {
      if (error instanceof BudgetExceeded) {
        outOfBudget = true;
        result.skipped += 1;
        result.problems.push(`${service}: skipped, ${error.message}`);
      } else if (error instanceof ChannelError || error instanceof EmailError) {
        result.problems.push(`${service}: ${error.message}`);
      } else {
        throw error;
      }
    }
  }
  if (result.delivered.length === 0 && outOfBudget) throw new BudgetExceeded();
  if (notifications.services.length === 0) result.problems.push("no notification channel is switched on");
  return result;
}
