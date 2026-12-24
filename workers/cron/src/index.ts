/**
 * The BreezeBot cron Worker: every 15 minutes, poll the households that
 * have waited longest and notify the ones whose advice has changed.
 *
 * It has no `fetch` handler and no address. Everything it does is in
 * `lib/poll.ts`, shared with the API Worker's status endpoint so the two
 * can't disagree about what a house should do.
 */
import { makeCtx } from "../../lib/context";
import { DEFAULT_CRON_MAX_SUBREQUESTS, positiveInt, type Env } from "../../lib/env";
import { runBatch } from "../../lib/poll";

// Cloudflare's own ceiling on the paid plan is 10,000 per invocation.
const MAX_SUBREQUESTS = 9000;

export default {
  async scheduled(_controller: ScheduledController, env: Env): Promise<void> {
    const budget = positiveInt(env.CRON_MAX_SUBREQUESTS, DEFAULT_CRON_MAX_SUBREQUESTS, MAX_SUBREQUESTS);
    // Anything that escapes runBatch (the database being unreachable, say)
    // is left to fail the invocation, so it shows up as failed in the dashboard.
    await runBatch(makeCtx(env, budget), Math.floor(Date.now() / 1000));
  },
} satisfies ExportedHandler<Env>;
