/**
 * The settings document: what is stored for each user, the JSON the app
 * sees (`GET /api/preferences`), and how a partial update is applied
 * (`PUT /api/preferences`).
 *
 * This mirrors `preferences_json` and `apply_preferences` in
 * `src/nightcool/web/app.py`, so the one web app can talk to either
 * backend. Where the hosted service differs (no per-user API keys, three
 * notification channels, manual indoor temperature only) the difference is
 * in docs/API.md.
 */
import {
  defaultComfortFloor,
  defaultGating,
  defaultPrefs,
  defaultWarnings,
  defaultWindows,
  parseComfortFloor,
  parseGating,
  parsePrefs,
  parseSchedule,
  parseWarnings,
  parseWindows,
  starterSchedule,
  ValidationError,
  type ComfortFloor,
  type DailySchedule,
  type Gating,
  type Prefs,
  type WarningPrefs,
  type Window,
} from "../engine/models";
import { applyPreset, isPreset, matchingPreset, PRESETS } from "../engine/presets";
import { isValidTimeZone } from "../engine/time";
import { AQI_PROVIDER_KINDS, type AqiProviderKind } from "./aqi";
import type { Ctx } from "./context";
import { DEFAULT_INDOOR_F, emailConfigured, vapidPublicKey, webPushConfigured, type Env } from "./env";
import { geocode, GeocodeError, MAX_ADDRESS_LENGTH } from "./geocode";
import { assertPublicHttpsUrl, isObject, type JsonObject } from "./http";
import { lookupTimezone, WeatherError } from "./weather";

export const HOSTED_SERVICES = ["web_push", "ntfy", "email"] as const;
export type Service = (typeof HOSTED_SERVICES)[number];

export const DEFAULT_NTFY_SERVER = "https://ntfy.sh";

/**
 * The channels to offer: those this deployment is set up to deliver, plus
 * any the user already chose, so a channel the operator has since switched
 * off can still be turned off in the app.
 */
export function availableServices(env: Env, chosen: readonly Service[]): Service[] {
  const ready: Record<Service, boolean> = {
    web_push: webPushConfigured(env),
    ntfy: true,
    email: emailConfigured(env),
  };
  return HOSTED_SERVICES.filter((service) => ready[service] || chosen.includes(service));
}

export interface StoredLocation {
  address: string | null;
  latitude: number;
  longitude: number;
  timezone: string | null;
}

export interface StoredGating extends Gating {
  aqi_provider: AqiProviderKind;
}

export interface StoredNotifications {
  services: Service[];
  ntfy_topic: string | null;
  ntfy_server: string;
}

/** The JSON kept in `preferences.document`. */
export interface StoredPreferences {
  /** Null until setup has been done. Once set it always has coordinates. */
  location: StoredLocation | null;
  preset: string | null;
  schedule: DailySchedule;
  comfort_floor: ComfortFloor;
  prefs: Prefs;
  warnings: WarningPrefs;
  gating: StoredGating;
  windows: Window[];
  notifications: StoredNotifications;
}

/** The row in `user_state`. */
export interface UserState {
  active: boolean;
  onboarded: boolean;
  last_polled_at: number | null;
  last_action: "open" | "close" | null;
  last_action_at: string | null;
  open_windows: string[];
  away_since: string | null;
  opens_at: string | null;
  last_close_cause: string | null;
  last_close_at: string | null;
  indoor_temp_f: number | null;
  indoor_temp_at: string | null;
  /** Null until windows have been opened since the reading was typed in. */
  indoor_estimate: StoredEstimate | null;
  last_signature: string | null;
}

/** The engine's `IndoorEstimate`, as it is kept in `user_state`. */
export interface StoredEstimate {
  temperature_f: number;
  at: string;
  typed_f: number;
  typed_at: string | null;
}

/** What a new account starts with: the same values a fresh self-hosted
 * config has, minus a notification channel (there is no console here). */
export function defaultPreferences(): StoredPreferences {
  return {
    location: null,
    preset: null,
    schedule: starterSchedule(),
    comfort_floor: defaultComfortFloor(),
    prefs: defaultPrefs(),
    warnings: defaultWarnings(),
    gating: { ...defaultGating(), aqi_provider: "auto" },
    windows: defaultWindows(),
    notifications: { services: [], ntfy_topic: null, ntfy_server: DEFAULT_NTFY_SERVER },
  };
}

/** Read a stored document, filling in anything an older version didn't have. */
export function parseStoredPreferences(text: string | null | undefined): StoredPreferences {
  const defaults = defaultPreferences();
  if (!text) return defaults;
  let doc: unknown;
  try {
    doc = JSON.parse(text);
  } catch {
    return defaults;
  }
  if (!isObject(doc)) return defaults;
  const stored = { ...defaults, ...doc } as StoredPreferences;
  stored.gating = { ...defaults.gating, ...(isObject(doc.gating) ? doc.gating : {}) } as StoredGating;
  stored.notifications = {
    ...defaults.notifications,
    ...(isObject(doc.notifications) ? doc.notifications : {}),
  } as StoredNotifications;
  return stored;
}


/** The settings document, as the app sees it. */
export function preferencesJson(
  env: Env,
  stored: StoredPreferences,
  state: UserState,
  account: { email: string; pushSubscriptions: number },
): JsonObject {
  const loc = stored.location;
  return {
    location: loc === null
      ? null
      : { address: loc.address, latitude: loc.latitude, longitude: loc.longitude, timezone: loc.timezone },
    preset: stored.preset ?? matchingPreset(stored.schedule, stored.comfort_floor, stored.prefs),
    schedule: stored.schedule,
    comfort_floor: { min_indoor_f: stored.comfort_floor.min_indoor_f },
    prefs: {
      hysteresis_f: stored.prefs.hysteresis_f,
      min_tolerable_outdoor_f: stored.prefs.min_tolerable_outdoor_f,
      quiet_hours_start: stored.prefs.quiet_hours_start,
      quiet_hours_end: stored.prefs.quiet_hours_end,
    },
    warnings: {
      warn_on_rain: stored.warnings.warn_on_rain,
      max_rain_chance_pct: stored.warnings.max_rain_chance_pct,
      warn_on_gusts: stored.warnings.warn_on_gusts,
      max_gust_mph: stored.warnings.max_gust_mph,
      bad_wind_sector_deg: stored.warnings.bad_wind_sector_deg,
    },
    gating: {
      max_dew_point_f: stored.gating.max_dew_point_f,
      max_aqi: stored.gating.max_aqi,
      aqi_provider: stored.gating.aqi_provider,
      // Keys belong to the deployment here, not to the user: these say
      // whether the operator has set one.
      airnow_key_set: Boolean(env.AIRNOW_API_KEY),
      purpleair_key_set: Boolean(env.PURPLEAIR_API_KEY),
    },
    windows: stored.windows,
    indoor: {
      source: "manual",
      temperature_f: state.indoor_temp_f,
      updated_at: state.indoor_temp_at,
      default_f: DEFAULT_INDOOR_F,
    },
    notifications: {
      services: stored.notifications.services,
      available: availableServices(env, stored.notifications.services),
      ntfy_topic: stored.notifications.ntfy_topic,
      ntfy_server: stored.notifications.ntfy_server,
      pushover_configured: false,
      email: { to_addr: account.email },
      web_push: { public_key: vapidPublicKey(env), subscriptions: account.pushSubscriptions },
    },
    onboarded: state.onboarded || loc !== null,
    can_save: true,
  };
}

// ---- applying a partial update -----------------------------------------------------

function present(body: JsonObject, key: string): boolean {
  // Like the Python model, a section sent as null is the same as not sent.
  return body[key] !== undefined && body[key] !== null;
}

/** A location that validates but may still need its coordinates or time
 * zone looked up. */
interface LocationDraft {
  address: string | null;
  latitude: number | null;
  longitude: number | null;
  timezone: string | null;
}

function coordinate(value: unknown, where: string, limit: number): number | null {
  if (value === undefined || value === null) return null;
  if (typeof value !== "number" || !Number.isFinite(value)) {
    throw new ValidationError(`${where}: must be a number`);
  }
  if (value < -limit || value > limit) {
    throw new ValidationError(`${where}: must be between ${-limit} and ${limit}`);
  }
  return value;
}

function draftLocation(current: StoredLocation | null, patch: unknown): LocationDraft {
  if (!isObject(patch)) throw new ValidationError("location: must be an object");
  // A new place replaces the old one outright, so stale coordinates or a
  // stale time zone can't outlive the address they belonged to.
  const moved = ["address", "latitude", "longitude"].some((key) => key in patch);
  const merged: JsonObject = { ...(moved || current === null ? {} : current), ...patch };

  let address: string | null = null;
  if (merged.address !== undefined && merged.address !== null) {
    if (typeof merged.address !== "string") throw new ValidationError("location.address: must be text");
    if (merged.address.length > MAX_ADDRESS_LENGTH) {
      throw new ValidationError(`location.address: at most ${MAX_ADDRESS_LENGTH} characters`);
    }
    address = merged.address.trim() || null;
  }
  const latitude = coordinate(merged.latitude, "location.latitude", 90);
  const longitude = coordinate(merged.longitude, "location.longitude", 180);

  let timezone: string | null = null;
  if (merged.timezone !== undefined && merged.timezone !== null && merged.timezone !== "") {
    if (typeof merged.timezone !== "string" || !isValidTimeZone(merged.timezone)) {
      throw new ValidationError(
        `location.timezone ${JSON.stringify(merged.timezone)} is not a known IANA time zone ` +
          "(expected something like 'America/Denver')",
      );
    }
    timezone = merged.timezone;
  }

  if ((latitude === null || longitude === null) && address === null) {
    throw new ValidationError("location requires either 'address' or both 'latitude' and 'longitude'");
  }
  return { address, latitude, longitude, timezone };
}

/**
 * Fill in what the draft lacks. The cron job needs coordinates for every
 * active user and can't stop to geocode, so an address-only location is
 * resolved here, once, when it is saved.
 */
async function completeLocation(ctx: Ctx, draft: LocationDraft): Promise<StoredLocation> {
  let { latitude, longitude } = draft;
  if (latitude === null || longitude === null) {
    try {
      const found = await geocode(ctx, draft.address as string);
      latitude = found.latitude;
      longitude = found.longitude;
    } catch (error) {
      if (error instanceof GeocodeError) throw new ValidationError(error.message);
      throw error;
    }
  }
  let timezone = draft.timezone;
  if (timezone === null) {
    try {
      const found = await lookupTimezone(ctx, latitude, longitude);
      timezone = found !== null && isValidTimeZone(found) ? found : null;
    } catch (error) {
      // Saving shouldn't fail because the weather service is having a bad
      // minute. The zone is picked up from the forecast later.
      if (!(error instanceof WeatherError)) throw error;
    }
  }
  return { address: draft.address, latitude, longitude, timezone };
}

function applyGating(current: StoredGating, patch: unknown): StoredGating {
  if (!isObject(patch)) throw new ValidationError("gating: must be an object");
  for (const key of ["airnow_api_key", "purpleair_api_key"]) {
    const value = patch[key];
    // An app that sends the whole form back with the key fields blank is
    // fine. An actual key is refused rather than silently dropped, so
    // nobody thinks it was saved.
    if (value !== undefined && value !== null && value !== "") {
      throw new ValidationError(
        `gating.${key}: the hosted service uses its own air-quality keys; you can't set one here`,
      );
    }
  }
  const gates = parseGating(current, patch);
  let provider = current.aqi_provider;
  if ("aqi_provider" in patch) {
    if (!(AQI_PROVIDER_KINDS as readonly unknown[]).includes(patch.aqi_provider)) {
      throw new ValidationError(`gating.aqi_provider: must be one of ${AQI_PROVIDER_KINDS.join(", ")}`);
    }
    provider = patch.aqi_provider as AqiProviderKind;
  }
  return { ...gates, aqi_provider: provider };
}

const NTFY_TOPIC_RE = /^[A-Za-z0-9_-]{1,64}$/;

function ntfyServer(value: unknown): string {
  if (value === null || value === "") return DEFAULT_NTFY_SERVER;
  let url: URL;
  try {
    // The Worker will POST to this host; see assertPublicHttpsUrl for what's refused.
    url = assertPublicHttpsUrl(value, "notifications.ntfy_server", 200);
  } catch (error) {
    throw new ValidationError((error as Error).message);
  }
  if (url.pathname !== "/" || url.search !== "" || url.hash !== "") {
    throw new ValidationError("notifications.ntfy_server: give just the server, like https://ntfy.sh");
  }
  return url.origin;
}

function applyNotifications(env: Env, current: StoredNotifications, patch: unknown): StoredNotifications {
  if (!isObject(patch)) throw new ValidationError("notifications: must be an object");
  const next: StoredNotifications = { ...current };

  if ("services" in patch) {
    if (!Array.isArray(patch.services)) throw new ValidationError("notifications.services: must be a list");
    const services: Service[] = [];
    for (const service of patch.services) {
      if (!(HOSTED_SERVICES as readonly unknown[]).includes(service)) {
        throw new ValidationError(
          `notifications.services: ${JSON.stringify(service)} is not available here; ` +
            `choose from ${HOSTED_SERVICES.join(", ")}`,
        );
      }
      if (!services.includes(service as Service)) services.push(service as Service);
    }
    next.services = services;
  }
  if ("ntfy_topic" in patch) {
    const topic = patch.ntfy_topic;
    if (topic === null || topic === "") {
      next.ntfy_topic = null;
    } else if (typeof topic !== "string" || !NTFY_TOPIC_RE.test(topic)) {
      throw new ValidationError(
        "notifications.ntfy_topic: use up to 64 letters, digits, hyphens or underscores",
      );
    } else {
      next.ntfy_topic = topic;
    }
  }
  if ("ntfy_server" in patch) next.ntfy_server = ntfyServer(patch.ntfy_server);

  // Each chosen channel has to have what it needs, or the first real
  // notification would be the one that fails.
  if (next.services.includes("ntfy") && !next.ntfy_topic) {
    throw new ValidationError("notifications.ntfy_topic is required for the ntfy channel");
  }
  if (next.services.includes("web_push") && !webPushConfigured(env)) {
    throw new ValidationError("notifications.services: web push is not set up on this server");
  }
  if (next.services.includes("email") && !emailConfigured(env)) {
    throw new ValidationError("notifications.services: email is not set up on this server");
  }
  return next;
}

/**
 * Apply a partial settings document and return the result; `current` is
 * not modified. Only the sections present change, and within a section
 * only the keys present — except `windows`, which replaces the list, and
 * `location`, where a new address or coordinates replace the place outright.
 *
 * Throws the engine's ValidationError for anything that doesn't validate.
 */
export async function applyPreferences(
  ctx: Ctx,
  current: StoredPreferences,
  body: JsonObject,
): Promise<StoredPreferences> {
  const next: StoredPreferences = structuredClone(current);
  const location = present(body, "location") ? draftLocation(current.location, body.location) : null;

  if (present(body, "preset")) {
    const key = body.preset;
    if (typeof key !== "string" || !isPreset(key)) {
      throw new ValidationError(
        `unknown preset ${JSON.stringify(key)}; choose one of ${Object.keys(PRESETS).join(", ")}`,
      );
    }
    const applied = applyPreset(key, next.schedule, next.comfort_floor, next.prefs);
    next.schedule = applied.schedule;
    next.comfort_floor = applied.comfort_floor;
    next.prefs = applied.prefs;
    next.preset = key;
  }
  if (present(body, "schedule")) next.schedule = parseSchedule(next.schedule, body.schedule);
  if (present(body, "comfort_floor")) {
    next.comfort_floor = parseComfortFloor(next.comfort_floor, body.comfort_floor);
  }
  if (present(body, "prefs")) next.prefs = parsePrefs(next.prefs, body.prefs);
  if (present(body, "warnings")) next.warnings = parseWarnings(next.warnings, body.warnings);
  if (present(body, "gating")) next.gating = applyGating(next.gating, body.gating);
  if (present(body, "windows")) next.windows = parseWindows(body.windows);
  if (present(body, "notifications")) {
    next.notifications = applyNotifications(ctx.env, next.notifications, body.notifications);
  }
  // Hand-tuned numbers no longer match the preset they started from.
  if (!present(body, "preset") && ["schedule", "comfort_floor", "prefs"].some((key) => present(body, key))) {
    next.preset = matchingPreset(next.schedule, next.comfort_floor, next.prefs);
  }
  // Last, because it is the only step that talks to another service: no
  // point looking an address up for a request that fails validation anyway.
  if (location !== null) next.location = await completeLocation(ctx, location);
  return next;
}
