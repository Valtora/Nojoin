// @vitest-environment node
import { promisify } from "node:util";

import { afterEach, describe, expect, it, vi } from "vitest";

import type { PendingTimerRule } from "./pendingTimerAllowlist";
import {
  armingFile,
  createPendingTimerTracker,
  leakError,
  leakMessage,
  type PendingTimerRules,
  type TimerFunctions,
} from "./pendingTimers";

const THIS_FILE = /\/src\/test\/pendingTimers\.test\.ts$/;
const NO_RULES: PendingTimerRules = { cleared: [], allowed: [] };

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

// Each tracker wraps the global timers, which the shared setup already
// tracks, so every test clears what its tracker left before that check runs.
const trackers: Array<{ clearAll: () => void }> = [];

function trackerFor(rules: PendingTimerRules = NO_RULES) {
  const target = {} as TimerFunctions;
  const real: TimerFunctions = { setTimeout, setInterval, clearTimeout, clearInterval };
  const tracker = createPendingTimerTracker(target, real, rules);
  trackers.push(tracker);
  return { target, tracker };
}

function rule(maxDelayMs: number): PendingTimerRule {
  return { module: THIS_FILE, maxDelayMs, reason: "test" };
}

afterEach(() => {
  for (const tracker of trackers.splice(0)) tracker.clearAll();
});

describe("pending timer check", () => {
  it("reports and clears a timeout its test left pending, naming where it was armed", async () => {
    const { target, tracker } = trackerFor();
    const fired = vi.fn();

    tracker.startTest("a");
    target.setTimeout(fired, 0);
    const leaked = tracker.endTest();
    await sleep(10);

    expect(fired).not.toHaveBeenCalled();
    expect(leaked).toHaveLength(1);
    expect(leaked[0]).toMatchObject({ kind: "setTimeout", delay: 0 });
    expect(armingFile(leaked[0])).toMatch(THIS_FILE);
    const message = leakMessage(leaked);
    expect(message).toContain("This test left a timer pending.");
    expect(message).toContain("setTimeout, 0 ms, armed at:");
    expect(message).toMatch(/^ {4}(\S+ \()?src\/test\/pendingTimers\.test\.ts:\d+:\d+\)?$/m);
    expect(message).not.toMatch(/node_modules\/vitest|^\s+at /m);
    expect(leakError(leaked).stack).toMatch(/^Error: This test left[^]*\n\s+at .*pendingTimers\.test\.ts:\d+:\d+/);
  });

  it("does not report a timeout that fired or was cleared, by handle or by id", async () => {
    const { target, tracker } = trackerFor();
    const fired = vi.fn();

    tracker.startTest("a");
    target.setTimeout(fired, 0);
    target.clearTimeout(target.setTimeout(() => {}, 1000));
    target.clearTimeout(Number(target.setTimeout(() => {}, 1000)));
    await sleep(10);

    expect(fired).toHaveBeenCalledOnce();
    expect(tracker.endTest()).toEqual([]);
  });

  it("reports an interval until it is cleared, even after it has fired", async () => {
    const { target, tracker } = trackerFor();
    const ticked = vi.fn();

    tracker.startTest("a");
    target.clearInterval(target.setInterval(() => {}, 1000));
    target.setInterval(ticked, 1);
    await sleep(10);

    expect(ticked).toHaveBeenCalled();
    expect(tracker.endTest()).toMatchObject([{ kind: "setInterval", delay: 1 }]);
  });

  it("clears a timer that a cleared rule covers without reporting it", async () => {
    const { target, tracker } = trackerFor({ cleared: [rule(Infinity)], allowed: [] });
    const fired = vi.fn();

    tracker.startTest("a");
    target.setTimeout(fired, 0);
    expect(tracker.endTest()).toEqual([]);
    await sleep(10);

    expect(fired).not.toHaveBeenCalled();
  });

  it("leaves a timer that an allowed rule covers to run, up to the rule's delay", async () => {
    const { target, tracker } = trackerFor({ cleared: [], allowed: [rule(5)] });
    const allowed = vi.fn();
    const tooLong = vi.fn();

    tracker.startTest("a");
    target.setTimeout(allowed, 5);
    target.setTimeout(tooLong, 6);
    const leaked = tracker.endTest();
    await sleep(20);

    expect(leaked).toMatchObject([{ delay: 6 }]);
    expect(allowed).toHaveBeenCalledOnce();
    expect(tooLong).not.toHaveBeenCalled();
  });

  it("lets allowed timeouts fire before it checks, so a timer one of them clears is not reported", async () => {
    const { target, tracker } = trackerFor({ cleared: [], allowed: [rule(1)] });

    tracker.startTest("a");
    const debounce = target.setTimeout(() => {}, 400);
    target.setTimeout(() => target.clearTimeout(debounce), 1);
    await tracker.settle();

    expect(tracker.endTest()).toEqual([]);
  });

  it("stops waiting for allowed timeouts after its limit", async () => {
    const { target, tracker } = trackerFor({ cleared: [], allowed: [rule(1)] });
    const again = () => {
      target.setTimeout(again, 1);
    };

    tracker.startTest("a");
    again();
    const started = performance.now();
    await tracker.settle(5);

    expect(performance.now() - started).toBeLessThan(500);
    expect(tracker.endTest()).toEqual([]);
  });

  it("checks only the timers the ending test armed, and clears the rest at the end", async () => {
    const { target, tracker } = trackerFor();
    const outside = vi.fn();

    target.setTimeout(outside, 0);
    tracker.startTest("a");
    target.setTimeout(() => {}, 1000);
    expect(tracker.endTest()).toHaveLength(1);
    tracker.startTest("b");
    expect(tracker.endTest()).toEqual([]);
    tracker.clearAll();
    await sleep(10);

    expect(outside).not.toHaveBeenCalled();
  });

  it("keeps the timer functions' promisified forms", async () => {
    const { target } = trackerFor();

    await expect(promisify(target.setTimeout)(0, "done")).resolves.toBe("done");
  });
});
