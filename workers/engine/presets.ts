/**
 * Comfort presets — a port of `src/nightcool/presets.py`. Same table, same
 * rules; `engine.test.ts` checks the two stay in step.
 */
import {
  WEEKDAY_KEYS,
  type ComfortFloor,
  type DailySchedule,
  type Prefs,
} from "./models";

export interface Preset {
  key: string;
  name: string;
  tagline: string;
  description: string;
  /** null on "custom": leave whatever the user has. */
  target_f: number | null;
  min_indoor_f: number | null;
  min_tolerable_outdoor_f: number | null;
  band_f: [number, number] | null;
}

export const PRESETS: Record<string, Preset> = {
  comfort_first: {
    key: "comfort_first",
    name: "Comfort first",
    tagline: "70–74°F, the ASHRAE 55 comfort band",
    description:
      "Cool the house toward 72°F and stop before it drops under 70°F. " +
      "Fewer pings, never chilly.",
    target_f: 72.0,
    min_indoor_f: 70.0,
    min_tolerable_outdoor_f: 55.0,
    band_f: [70.0, 74.0],
  },
  energy_saver: {
    key: "energy_saver",
    name: "Energy saver",
    tagline: "Pre-cool to 68°F so the AC starts late",
    description:
      "Bank as much free cooling overnight as you can: down to 68°F, " +
      "following the DOE's 68°F / 78°F setpoint guidance, so the house " +
      "coasts well into the next afternoon.",
    target_f: 68.0,
    min_indoor_f: 64.0,
    min_tolerable_outdoor_f: 50.0,
    band_f: [68.0, 78.0],
  },
  cool_sleeper: {
    key: "cool_sleeper",
    name: "Cool sleeper",
    tagline: "65°F overnight for people who sleep cold",
    description:
      "Pull the bedroom down to 65°F overnight and let it drift back " +
      "toward 70°F during the day.",
    target_f: 65.0,
    min_indoor_f: 62.0,
    min_tolerable_outdoor_f: 48.0,
    band_f: [65.0, 70.0],
  },
  custom: {
    key: "custom",
    name: "Custom",
    tagline: "Set every number yourself",
    description: "No preset applied. You choose the target, floor and limits.",
    target_f: null,
    min_indoor_f: null,
    min_tolerable_outdoor_f: null,
    band_f: null,
  },
};

export const DEFAULT_PRESET = "comfort_first";

export function isPreset(key: string): boolean {
  return Object.prototype.hasOwnProperty.call(PRESETS, key);
}

/** Copies of the three settings groups with `key` applied. Leave times and
 * quiet hours are kept; "custom" changes nothing. */
export function applyPreset(
  key: string,
  schedule: DailySchedule,
  comfortFloor: ComfortFloor,
  prefs: Prefs,
): { schedule: DailySchedule; comfort_floor: ComfortFloor; prefs: Prefs } {
  const preset = PRESETS[key];
  if (!preset || !isPreset(key)) {
    throw new Error(`unknown preset '${key}'; choose one of ${Object.keys(PRESETS).join(", ")}`);
  }
  if (preset.target_f === null) {
    return { schedule, comfort_floor: comfortFloor, prefs };
  }
  const next = { ...schedule };
  for (const day of WEEKDAY_KEYS) {
    next[day] = { ...schedule[day], target_f: preset.target_f };
  }
  return {
    schedule: next,
    comfort_floor: { ...comfortFloor, min_indoor_f: preset.min_indoor_f as number },
    prefs: { ...prefs, min_tolerable_outdoor_f: preset.min_tolerable_outdoor_f as number },
  };
}

/** The preset whose numbers these settings currently equal, else "custom". */
export function matchingPreset(
  schedule: DailySchedule,
  comfortFloor: ComfortFloor,
  prefs: Prefs,
): string {
  const targets = new Set(WEEKDAY_KEYS.map((day) => schedule[day].target_f));
  if (targets.size === 1) {
    const [target] = [...targets];
    for (const preset of Object.values(PRESETS)) {
      if (
        preset.target_f === target &&
        preset.min_indoor_f === comfortFloor.min_indoor_f &&
        preset.min_tolerable_outdoor_f === prefs.min_tolerable_outdoor_f
      ) {
        return preset.key;
      }
    }
  }
  return "custom";
}
