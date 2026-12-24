/**
 * Number formatting that matches Python's `f"{x:.0f}"` and `f"{x:.1f}"`.
 *
 * The engine writes numbers into its messages, and the two implementations
 * must produce the same text. Both languages round the exact binary value,
 * so they agree everywhere except on exact ties (62.5 to no decimals, 62.25
 * to one), where Python rounds half to even and `toFixed` rounds half up.
 * These helpers settle ties Python's way.
 */

function halfEven(magnitude: number, scale: number): number {
  // Only called on exact ties, where magnitude * scale is exactly n + 0.5.
  const lower = Math.floor(magnitude * scale);
  return lower % 2 === 0 ? lower : lower + 1;
}

function sign(x: number): string {
  return x < 0 || Object.is(x, -0) ? "-" : "";
}

/** `f"{x:.0f}"` */
export function fmt0(x: number): string {
  const isTie = Number.isInteger(x * 2) && !Number.isInteger(x);
  if (!isTie) return x.toFixed(0);
  return sign(x) + String(halfEven(Math.abs(x), 1));
}

/** `f"{x:.1f}"` */
export function fmt1(x: number): string {
  // A double is exactly k/20 with k odd only when it is an odd number of quarters.
  const isTie = Number.isInteger(x * 4) && !Number.isInteger(x * 2);
  if (!isTie) return x.toFixed(1);
  const tenths = halfEven(Math.abs(x), 10);
  return `${sign(x)}${Math.floor(tenths / 10)}.${tenths % 10}`;
}
