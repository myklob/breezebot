/**
 * The polling loop, hosted: for each active user, take a snapshot, run
 * the engine, and notify if what they should do has changed since they
 * were last told. `pollUser` is `daemon.run_once` from the Python
 * backend; `runBatch` is what the cron Worker calls every 15 minutes.
 */
import { advance, formatNotification, newsIn, type WindowState } from "../engine/engine";
import { fmt1 } from "../engine/format";
import { sameInstant, toIso, type LocalTime } from "../engine/time";
import type { Ctx } from "./context";
import {
  listUsersToPoll,
  markPolled,
  purgeExpired,
  savePollOutcome,
  type PollOutcome,
  type PollRow,
} from "./db";
import { DEFAULT_CRON_BATCH_SIZE, positiveInt } from "./env";
import { decisionSignature } from "./history";
import { BudgetExceeded, safeErrorText } from "./http";
import { sendNotification } from "./notify";
import { takeSnapshot } from "./snapshot";

// The most users one run will look at, whatever CRON_BATCH_SIZE says. They
// are polled one after another, and a run has to be done before the next
// one starts 15 minutes later.
const MAX_BATCH_SIZE = 400;

// Don't start on a user with fewer outbound requests than this in hand:
// a cold poll is a grid lookup, a forecast, gusts and up to three
// air-quality sources.
const MIN_BUDGET_PER_USER = 6;

function sameWindowState(a: WindowState, b: WindowState): boolean {
  return (
    a.last_action === b.last_action &&
    sameInstant(a.last_action_at, b.last_action_at) &&
    sameInstant(a.away_since, b.away_since) &&
    sameInstant(a.opens_at, b.opens_at) &&
    a.last_close_cause === b.last_close_cause &&
    sameInstant(a.last_close_at, b.last_close_at) &&
    a.open_windows.length === b.open_windows.length &&
    a.open_windows.every((id, i) => id === b.open_windows[i])
  );
}

function stamp(at: LocalTime | null): string | null {
  return at === null ? null : toIso(at);
}

export interface PollResult {
  action: string;
  cause: string | null;
  /** The engine wanted to tell the user something. */
  notify: boolean;
  /** At least one channel took the message. */
  sent: boolean;
}

/**
 * One poll cycle for one user: snapshot, decide, notify if due, and write
 * down what happened.
 *
 * If a notification was due and no channel delivered it, the window state
 * is left exactly as it was, so the next poll tries again.
 *
 * Someone with no channel switched on is following along in the app. For
 * them the advice counts as given, the same way the self-hosted daemon
 * counts a line in its own log: the state moves on, so the dashboard goes
 * from "open the windows" to "close the windows" at the right times, and
 * the history fills in.
 */
export async function pollUser(ctx: Ctx, row: PollRow, nowEpoch: number): Promise<PollResult> {
  const { prefs, state, user } = row;
  // The first household of a run has the whole allowance. If that isn't
  // enough for all its devices, waiting for the next run won't help.
  const canWait = ctx.budget.used > 0;
  const snap = await takeSnapshot(ctx, prefs, state, { nowEpoch, airQuality: "gate" });
  const decision = snap.decision;
  const [notify, advanced] = advance(decision, snap.window_state, snap.now, {
    schedule: prefs.schedule,
    prefs: prefs.prefs,
  });
  const news = notify ? newsIn(decision, snap.window_state, advanced) : decision;
  // Given the time, an advance notice says when: "Open the windows at 23:00".
  const [title, body] = formatNotification(news, prefs.windows, snap.now);

  const outcome: PollOutcome = {};
  const appOnly = prefs.notifications.services.length === 0;
  let newState = advanced;
  let sent = false;
  if (notify && !appOnly) {
    const result = await sendNotification(ctx, user, prefs.notifications, title, body, nowEpoch, canWait);
    sent = result.delivered.length > 0;
    if (result.goneEndpoints.length > 0) outcome.goneEndpoints = result.goneEndpoints;
    if (!sent) {
      console.warn(`poll: notification not delivered (${result.problems.length} channel problem(s))`);
      newState = snap.window_state;
    } else if (result.skipped > 0) {
      console.warn(`poll: ${result.skipped} device(s) or channel(s) not told: this run is out of outbound requests`);
    }
  }
  const told = notify && (sent || appOnly);
  if (!sameWindowState(newState, snap.window_state)) {
    outcome.window = {
      last_action: newState.last_action === "open" || newState.last_action === "close" ? newState.last_action : null,
      last_action_at: stamp(newState.last_action_at),
      open_windows: [...newState.open_windows],
      away_since: stamp(newState.away_since),
      opens_at: stamp(newState.opens_at),
      last_close_cause: newState.last_close_cause,
      last_close_at: stamp(newState.last_close_at),
    };
  }
  const estimate = snap.indoor_estimate;
  if (newState.last_action === "open" || estimate.temperature_f !== estimate.typed_f) {
    // Until windows have been opened, the typed-in reading says it all.
    outcome.estimate = { ...estimate, at: toIso(estimate.at) };
  }

  // With no forecast there was no real decision to remember, unless it was
  // "close up": the comfort floor needs no forecast. Otherwise a row is
  // written when the advice changed or a notification went out; polls that
  // repeat the last recommendation aren't history.
  const current = snap.forecast[0];
  if (current !== undefined || told) {
    const signature = decisionSignature(decision.action, decision.cause, decision.eligible_windows);
    if (told || state.last_signature !== signature) {
      outcome.decision = {
        signature,
        row: {
          ts: toIso(snap.now),
          ts_epoch: nowEpoch,
          action: decision.action,
          cause: decision.cause,
          title,
          reason: decision.reason,
          windows: [...decision.eligible_windows],
          indoor_f: Number(fmt1(snap.decision_indoor_f)),
          outdoor_f: current?.temperature_f ?? null,
          notified: told,
          open_at: told && decision.action === "open" ? stamp(newState.opens_at) : null,
        },
      };
    }
  }
  await savePollOutcome(ctx.env.DB, user.id, outcome, nowEpoch);
  return { action: decision.action, cause: decision.cause, notify, sent };
}

export interface BatchResult {
  /** Users whose poll completed. */
  polled: number;
  /** Notifications delivered. */
  notified: number;
  /** Users whose poll threw. They go to the back of the queue like anyone else. */
  failed: number;
  /** Users left for the next run because the request budget ran low. */
  deferred: number;
}

/**
 * Poll the users who have waited longest. One user failing never stops
 * the rest, and the run ends early, cleanly, when it is about to run out
 * of outbound requests: whoever wasn't reached keeps their place at the
 * front of the queue.
 */
export async function runBatch(ctx: Ctx, nowEpoch: number): Promise<BatchResult> {
  const size = positiveInt(ctx.env.CRON_BATCH_SIZE, DEFAULT_CRON_BATCH_SIZE, MAX_BATCH_SIZE);
  const rows = await listUsersToPoll(ctx.env.DB, size);
  const result: BatchResult = { polled: 0, notified: 0, failed: 0, deferred: 0 };
  for (let i = 0; i < rows.length; i++) {
    const row = rows[i] as PollRow;
    if (ctx.budget.remaining < MIN_BUDGET_PER_USER) {
      result.deferred = rows.length - i;
      break;
    }
    try {
      // Stamped before the poll, not after. Cloudflare ends a run that uses
      // too much CPU on the spot, with nothing thrown and nothing saved. If
      // that happens here it costs this household its turn; stamped after,
      // the next run would start with the same household and end the same
      // way, and nobody behind it would ever be polled.
      await markPolled(ctx.env.DB, row.user.id, nowEpoch);
      const poll = await pollUser(ctx, row, nowEpoch);
      result.polled += 1;
      if (poll.sent) result.notified += 1;
    } catch (error) {
      if (error instanceof BudgetExceeded) {
        // Not this household's fault: it keeps its place in the queue.
        try {
          await markPolled(ctx.env.DB, row.user.id, row.state.last_polled_at);
        } catch {
          // Then it waits one round like everyone else.
        }
        result.deferred = rows.length - i;
        break;
      }
      result.failed += 1;
      // The id is a random UUID; nothing about the person goes in the log.
      console.error(`poll failed for user ${row.user.id}: ${safeErrorText(error)}`);
    }
  }
  try {
    await purgeExpired(ctx.env.DB, nowEpoch);
  } catch (error) {
    console.warn(`housekeeping failed: ${safeErrorText(error)}`);
  }
  console.log(
    `poll run: ${result.polled} polled, ${result.notified} notified, ${result.failed} failed, ` +
      `${result.deferred} deferred, ${ctx.budget.used} outbound requests`,
  );
  return result;
}
