/**
 * Clock utilities for trace v6.
 *
 * Provides wall-clock time (for display / cross-component alignment) and
 * monotonic time (for duration calculations), both in nanoseconds.
 *
 * On Node.js, process.hrtime.bigint() provides nanosecond-resolution
 * monotonic time. Wall-clock time uses Date.now(), expressed in nanoseconds
 * with millisecond precision. The clocks have unrelated origins.
 */

import { hrtime } from "node:process";

/** Monotonic time in nanoseconds (arbitrary origin, only deltas matter). */
export function monotonicNowNs(): bigint {
  return hrtime.bigint();
}

/**
 * Wall-clock time in nanoseconds since Unix epoch.
 *
 * Do not add hrtime's fractional second: it has no relationship to the
 * wall clock and would shift each event by a different amount up to one second.
 */
export function wallClockNowNs(): bigint {
  return BigInt(Date.now()) * 1_000_000n;
}

/**
 * Description of the clock source for trace metadata.
 */
export const CLOCK_SOURCE_DESCRIPTION =
  "Date.now() for wall clock; process.hrtime.bigint() for monotonic";

export const CLOCK_PRECISION = "wall: millisecond; monotonic: nanosecond resolution";

/**
 * Compute duration in nanoseconds from two monotonic timestamps.
 * Returns 0n if start > end (should not happen with correct usage).
 */
export function durationNs(startMonotonicNs: bigint, endMonotonicNs: bigint): bigint {
  if (endMonotonicNs < startMonotonicNs) return 0n;
  return endMonotonicNs - startMonotonicNs;
}
