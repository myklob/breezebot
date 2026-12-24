/**
 * Geohash, just enough of it to bucket nearby houses together.
 *
 * Five characters is a cell of roughly 5 km by 5 km. Houses in one cell
 * share a cached forecast and air-quality reading, and the air-quality
 * services are asked about the cell's centre rather than anyone's home.
 */

const ALPHABET = "0123456789bcdefghjkmnpqrstuvwxyz";

export const CELL_PRECISION = 5;

export function geohashEncode(latitude: number, longitude: number, precision = CELL_PRECISION): string {
  let latLo = -90, latHi = 90, lonLo = -180, lonHi = 180;
  let hash = "";
  let bits = 0;
  let value = 0;
  let evenBit = true; // Bits alternate longitude, latitude, starting with longitude.
  while (hash.length < precision) {
    if (evenBit) {
      const mid = (lonLo + lonHi) / 2;
      if (longitude >= mid) { value = value * 2 + 1; lonLo = mid; } else { value *= 2; lonHi = mid; }
    } else {
      const mid = (latLo + latHi) / 2;
      if (latitude >= mid) { value = value * 2 + 1; latLo = mid; } else { value *= 2; latHi = mid; }
    }
    evenBit = !evenBit;
    bits += 1;
    if (bits === 5) {
      hash += ALPHABET[value];
      bits = 0;
      value = 0;
    }
  }
  return hash;
}

/** The centre of a geohash cell. */
export function geohashCenter(hash: string): { latitude: number; longitude: number } {
  let latLo = -90, latHi = 90, lonLo = -180, lonHi = 180;
  let evenBit = true;
  for (const char of hash.toLowerCase()) {
    const index = ALPHABET.indexOf(char);
    if (index < 0) throw new Error(`invalid geohash ${JSON.stringify(hash)}`);
    for (let bit = 4; bit >= 0; bit--) {
      const set = ((index >> bit) & 1) === 1;
      if (evenBit) {
        const mid = (lonLo + lonHi) / 2;
        if (set) lonLo = mid; else lonHi = mid;
      } else {
        const mid = (latLo + latHi) / 2;
        if (set) latLo = mid; else latHi = mid;
      }
      evenBit = !evenBit;
    }
  }
  return { latitude: (latLo + latHi) / 2, longitude: (lonLo + lonHi) / 2 };
}
