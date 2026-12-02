import { join, sep } from "node:path";

import { afterAll, afterEach, beforeEach } from "vitest";

import {
  ALLOWED_PENDING_TIMERS,
  CLEARED_AFTER_EACH_TEST,
  type PendingTimerRule,
} from "./pendingTimerAllowlist";

/**
 * Fails a test that leaves a real timer pending (#1023).
 *
 * Vitest tears the jsdom environment down when a file's last test ends, but
 * Node's timers outlive it: a timer armed by a test and still pending can fire
 * afterwards, find no `window`, and fail the run with an unhandled error
 * although every test passed (#1003). Whether it does depends on how long the
 * worker lives after teardown, so the check runs after each test instead: any
 * `setTimeout` or `setInterval` the test armed and did not clear or let fire
 * fails that test, with the stack that armed it.
 *
 * Timers that `pendingTimerAllowlist.ts` allows are given a moment to fire
 * first, and are left alone if they have not. Fake timers are not affected:
 * while `vi.useFakeTimers()` is on, the calls go to the fake clock, which never
 * fires after teardown. Timers armed outside a test, at import or in
 * `beforeAll`, are not checked; every timer still pending when the file's hooks
 * have run is cleared before the environment goes.
 */

export type TimerKind = "setTimeout" | "setInterval";

export interface TrackedTimer {
  kind: TimerKind;
  delay: number;
  testId: string | null;
  /** Captured when the timer was armed; V8 formats `stack` on first read. */
  origin: { stack?: string };
}

export type TimerFunctions = Pick<
  typeof globalThis,
  "setTimeout" | "setInterval" | "clearTimeout" | "clearInterval"
>;

export interface PendingTimerRules {
  cleared: readonly PendingTimerRule[];
  allowed: readonly PendingTimerRule[];
}

type TimerHandle = Parameters<typeof clearTimeout>[0];

const STACK_FRAMES_SHOWN = 6;
// Longer than the longest allowed timeout, ProseMirror's 20 ms.
const SETTLE_LIMIT_MS = 50;
// Not `new URL(..., import.meta.url)`: jsdom's URL resolves it to "/".
const FRONTEND_ROOT = join(import.meta.dirname, "..", "..") + sep;
// Frames that say nothing about who armed the timer: Vitest running the test,
// and the promise plumbing between it and the test.
const RUNNER_FRAME = /node_modules\/(vitest|@vitest)\/|\(<anonymous>\)|\(node:/;

function stackFrames(timer: TrackedTimer): string[] {
  return (timer.origin.stack ?? "")
    .split("\n")
    .filter((line) => line.trimStart().startsWith("at "))
    .map((line) => line.trim().replace(/file:\/\//g, ""));
}

/** The file that called `setTimeout` or `setInterval`. */
export function armingFile(timer: TrackedTimer): string {
  const frame = stackFrames(timer)[0] ?? "";
  const location = /\(?([^\s()]+?):\d+:\d+\)?$/.exec(frame);
  return location ? location[1] : frame;
}

function matches(rules: readonly PendingTimerRule[], timer: TrackedTimer): boolean {
  const file = armingFile(timer);
  return rules.some((rule) => rule.module.test(file) && timer.delay <= rule.maxDelayMs);
}

function describeTimer(timer: TrackedTimer): string {
  // Without the leading "at", which would make Vitest read these lines of
  // the message as the error's own stack.
  const frames = stackFrames(timer)
    .filter((frame) => !RUNNER_FRAME.test(frame))
    .slice(0, STACK_FRAMES_SHOWN)
    .map((frame) => `    ${frame.slice("at ".length).replaceAll(FRONTEND_ROOT, "")}`);
  return [`  ${timer.kind}, ${timer.delay} ms, armed at:`, ...frames].join("\n");
}

export function leakMessage(leaked: readonly TrackedTimer[]): string {
  const count = leaked.length === 1 ? "a timer" : `${leaked.length} timers`;
  return [
    `This test left ${count} pending. A timer that outlives the test that armed it can fire after`,
    "the test environment is torn down and fail the run (#1023). Await what the timer does, clear",
    "it where it should be cleared (on unmount, for a component), or use fake timers.",
    'docs/DEVELOPMENT.md, "Frontend Test Reliability", has the details and the allowlist.',
    "",
    ...leaked.map(describeTimer),
  ].join("\n");
}

/**
 * The error a leaking test fails with. Its stack is where the first timer was
 * armed, so Vitest shows that line of source rather than this file's hook.
 */
export function leakError(leaked: readonly TrackedTimer[]): Error {
  const error = new Error(leakMessage(leaked));
  const armedAt = (leaked[0]?.origin.stack ?? "").split("\n").filter((line) => /^\s+at /.test(line));
  error.stack = [`${error.name}: ${error.message}`, ...armedAt].join("\n");
  return error;
}

/**
 * Replaces `target`'s timer functions with ones that record every timer armed
 * through them, calling `real` underneath.
 */
export function createPendingTimerTracker(
  target: TimerFunctions,
  real: TimerFunctions,
  rules: PendingTimerRules,
) {
  const pending = new Map<unknown, TrackedTimer>();
  let currentTestId: string | null = null;

  const forget = (handle: unknown) => {
    if (handle === undefined || handle === null) return;
    if (pending.delete(handle) || typeof handle === "object") return;
    // Node also accepts the timer's numeric id, which `Number(timeout)` gives.
    for (const key of pending.keys()) {
      if (Number(key) === Number(handle)) {
        pending.delete(key);
        return;
      }
    }
  };

  const clear = (handle: unknown, timer: TrackedTimer) => {
    pending.delete(handle);
    if (timer.kind === "setTimeout") real.clearTimeout(handle as TimerHandle);
    else real.clearInterval(handle as TimerHandle);
  };

  const track = (kind: TimerKind) => {
    const arm = real[kind] as (...args: unknown[]) => unknown;
    const tracked = function (handler: unknown, delay?: unknown, ...args: unknown[]) {
      if (typeof handler !== "function") return arm(handler, delay, ...args);
      const origin: { stack?: string } = {};
      Error.captureStackTrace(origin, tracked);
      const callback = function (this: unknown, ...callbackArgs: unknown[]) {
        if (kind === "setTimeout") pending.delete(handle);
        return Reflect.apply(handler, this, callbackArgs);
      };
      const handle = arm(callback, delay, ...args);
      pending.set(handle, { kind, delay: Number(delay) || 0, testId: currentTestId, origin });
      return handle;
    };
    // util.promisify(setTimeout) reads a symbol property off the function.
    for (const key of Object.getOwnPropertySymbols(arm)) {
      Object.defineProperty(tracked, key, Object.getOwnPropertyDescriptor(arm, key)!);
    }
    return tracked;
  };

  target.setTimeout = track("setTimeout") as typeof setTimeout;
  target.setInterval = track("setInterval") as typeof setInterval;
  target.clearTimeout = ((handle?: TimerHandle) => {
    forget(handle);
    real.clearTimeout(handle);
  }) as typeof clearTimeout;
  target.clearInterval = ((handle?: TimerHandle) => {
    forget(handle);
    real.clearInterval(handle);
  }) as typeof clearInterval;

  const allowedTimeoutPending = () =>
    [...pending.values()].some(
      (timer) =>
        timer.testId === currentTestId &&
        timer.kind === "setTimeout" &&
        matches(rules.allowed, timer),
    );

  return {
    startTest(testId: string) {
      currentTestId = testId;
    },

    /**
     * Lets the timeouts `rules.allowed` covers that the current test armed
     * fire, waiting at most about `limitMs`, so that they run in this test
     * rather than the next and can clear timers of their own: Tiptap destroys
     * an unmounted editor a millisecond later, and the editor's plugins clear
     * their timers then.
     */
    async settle(limitMs = SETTLE_LIMIT_MS): Promise<void> {
      // Counted in turns rather than read from the clock, which a test may
      // have left faked.
      for (let waited = 0; waited < limitMs && allowedTimeoutPending(); waited += 1) {
        await new Promise<void>((resolve) => {
          real.setTimeout(resolve, 1);
        });
      }
    },

    /**
     * Ends the current test. Clears its timers that `rules.cleared` covers,
     * and clears and returns the ones no rule covers. Timers `rules.allowed`
     * covers are left to run.
     */
    endTest(): TrackedTimer[] {
      const testId = currentTestId;
      currentTestId = null;
      const leaked: TrackedTimer[] = [];
      for (const [handle, timer] of [...pending]) {
        if (testId === null || timer.testId !== testId) continue;
        if (matches(rules.cleared, timer)) {
          clear(handle, timer);
        } else if (!matches(rules.allowed, timer)) {
          leaked.push(timer);
          clear(handle, timer);
        }
      }
      return leaked;
    },

    /** Clears every timer still pending, whoever armed it. */
    clearAll() {
      for (const [handle, timer] of [...pending]) clear(handle, timer);
    },
  };
}

// Kept on the global so a second install in the same worker wraps Node's own
// timers, not the wrappers a previous file's setup left behind.
const REAL_TIMERS = Symbol.for("nojoin.test.realTimers");
type GlobalWithRealTimers = typeof globalThis & { [REAL_TIMERS]?: TimerFunctions };

export function installPendingTimerCheck(): void {
  const global = globalThis as GlobalWithRealTimers;
  global[REAL_TIMERS] ??= {
    setTimeout: globalThis.setTimeout,
    setInterval: globalThis.setInterval,
    clearTimeout: globalThis.clearTimeout,
    clearInterval: globalThis.clearInterval,
  };
  const tracker = createPendingTimerTracker(globalThis, global[REAL_TIMERS], {
    cleared: CLEARED_AFTER_EACH_TEST,
    allowed: ALLOWED_PENDING_TIMERS,
  });

  beforeEach((context) => {
    tracker.startTest(context.task.id);
  });

  // Registered before the setup's other afterEach hooks, so under Vitest's
  // default "stack" hook order it runs after them and after the test file's
  // own, once `cleanup()` has unmounted what the test rendered.
  afterEach(async (context) => {
    await tracker.settle();
    const leaked = tracker.endTest();
    // A test that already failed reports its own error; the timers it left
    // are cleared all the same.
    if (leaked.length > 0 && context.task.result?.state !== "fail") {
      throw leakError(leaked);
    }
  });

  afterAll(() => {
    tracker.clearAll();
  });
}
