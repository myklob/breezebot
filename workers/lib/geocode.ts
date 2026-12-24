/**
 * Address → coordinates with the US Census Geocoder: free, no key, and it
 * covers the same ground the National Weather Service does.
 */
import type { Ctx } from "./context";
import { describeFetchError } from "./http";

const CENSUS_URL = "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress";

export const MIN_ADDRESS_LENGTH = 3;
export const MAX_ADDRESS_LENGTH = 200;

/** The address could not be resolved. `message` is safe to show. */
export class GeocodeError extends Error {}

export interface GeocodeResult {
  latitude: number;
  longitude: number;
  matched_address: string;
}

/** Resolve `address`, taking the first match the Census returns. */
export async function geocode(ctx: Ctx, address: string): Promise<GeocodeResult> {
  const params = new URLSearchParams({ address, benchmark: "Public_AR_Current", format: "json" });
  let data: any;
  try {
    const response = await ctx.fetch(`${CENSUS_URL}?${params}`, { redirect: "follow" });
    if (!response.ok) throw new GeocodeError(`The Census Geocoder returned HTTP ${response.status}.`);
    data = await response.json();
  } catch (error) {
    if (error instanceof GeocodeError) throw error;
    throw new GeocodeError(`The Census Geocoder could not be reached (${describeFetchError(error)}).`);
  }
  const match = data?.result?.addressMatches?.[0];
  if (!match) throw new GeocodeError(`No match for address: ${JSON.stringify(address)}`);
  const latitude = Number(match.coordinates?.y);
  const longitude = Number(match.coordinates?.x);
  if (!Number.isFinite(latitude) || !Number.isFinite(longitude)) {
    throw new GeocodeError("The Census Geocoder sent a match without coordinates.");
  }
  return {
    latitude,
    longitude,
    matched_address: typeof match.matchedAddress === "string" ? match.matchedAddress : address,
  };
}
