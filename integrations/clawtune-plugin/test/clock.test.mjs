import assert from "node:assert/strict";
import test from "node:test";
import {wallClockNowNs, monotonicNowNs, durationNs} from "../dist/trace/clock.js";

test("wall timestamps do not include an unrelated monotonic fractional second", () => {
  const previous = Date.now;
  try {
    Date.now = () => 1795939505000;
    assert.equal(wallClockNowNs(), 1795939505000000000n);
    Date.now = () => 1795939505001;
    assert.equal(wallClockNowNs(), 1795939505001000000n);
    const started = monotonicNowNs();
    assert.ok(durationNs(started, monotonicNowNs()) >= 0n);
  } finally { Date.now = previous; }
});
