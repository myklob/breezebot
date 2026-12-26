/**
 * Outgoing email through Resend (https://resend.com): sign-in links and
 * the email notification channel.
 */
import type { Ctx } from "./context";
import { emailConfigured } from "./env";
import { BudgetExceeded, describeFetchError } from "./http";

const RESEND_URL = "https://api.resend.com/emails";

export class EmailError extends Error {}

export interface Email {
  to: string;
  subject: string;
  text: string;
  html?: string;
}

export function escapeHtml(text: string): string {
  return text
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

/**
 * Send one message. Throws EmailError, whose message never names the
 * recipient, or BudgetExceeded if this run has no requests left to send with.
 */
export async function sendEmail(ctx: Ctx, email: Email): Promise<void> {
  if (!emailConfigured(ctx.env)) throw new EmailError("email is not set up on this server");
  let response: Response;
  try {
    response = await ctx.fetch(RESEND_URL, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${ctx.env.RESEND_API_KEY}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        from: (ctx.env.EMAIL_FROM as string).trim(),
        to: [email.to],
        subject: email.subject,
        text: email.text,
        ...(email.html ? { html: email.html } : {}),
      }),
    });
  } catch (error) {
    if (error instanceof BudgetExceeded) throw error;
    throw new EmailError(`the email service could not be reached (${describeFetchError(error)})`);
  }
  if (!response.ok) throw new EmailError(`the email service returned HTTP ${response.status}`);
}
