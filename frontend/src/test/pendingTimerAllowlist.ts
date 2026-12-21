/**
 * Timers that may still be pending when the test that armed them ends (#1023).
 * `pendingTimers.ts` fails a test that leaves any other timer pending.
 *
 * A rule matches on the file that called `setTimeout` or `setInterval`, the
 * first frame of the arming stack, and on the delay. Keep each rule to one
 * module and say why its timer is safe to leave. A timer our own code arms
 * belongs here only when the test cannot reasonably await or clear it; the
 * usual fix is in the test, or in the component when it should clear the timer
 * on unmount.
 */
export interface PendingTimerRule {
  /** Matched against the path of the file that armed the timer. */
  module: RegExp;
  /** Matches only timers armed with at most this delay, in milliseconds. */
  maxDelayMs: number;
  /** Why a timer from this module may outlive its test. */
  reason: string;
}

/**
 * Cleared after every test without failing it. The notification store arms a
 * 5 or 10 second dismiss timer for every transient notification and keeps no
 * handle to it, so a test that shows a notification cannot clear it.
 */
export const CLEARED_AFTER_EACH_TEST: readonly PendingTimerRule[] = [
  {
    module: /\/src\/lib\/notificationStore\.ts$/,
    maxDelayMs: Number.POSITIVE_INFINITY,
    reason: "the transient notification's dismiss timer, which the store keeps no handle to",
  },
];

/**
 * Left to run. The check waits up to 50 ms for the timeouts among them to
 * fire, then neither fails the test for those still pending nor clears them.
 */
export const ALLOWED_PENDING_TIMERS: readonly PendingTimerRule[] = [
  {
    module: /\/node_modules\/jsdom\/lib\/jsdom\/browser\/RenderingScheduler\.js$/,
    maxDelayMs: 1000 / 60,
    reason:
      "jsdom's own animation frame and style update timer, which it stops when idle and when the " +
      "window closes. Clearing it from outside leaves jsdom thinking it still runs, and no " +
      "requestAnimationFrame callback fires again in that file.",
  },
  {
    module: /\/node_modules\/@tiptap\/react\/dist\/index\.js$/,
    maxDelayMs: 1,
    reason:
      "useEditor destroys an unmounted editor a millisecond later, in case React mounts it " +
      "again (EditorInstanceManager.scheduleDestroy). Every test that renders an editor arms it " +
      "when cleanup() unmounts the editor, after the test itself has ended.",
  },
  {
    module: /\/node_modules\/@tiptap\/core\/dist\/index\.js$/,
    maxDelayMs: 0,
    reason:
      "Editor.mount focuses the new editor and emits `create` on the next task, and returns at " +
      "once if the editor has been destroyed by then.",
  },
  {
    module: /\/node_modules\/prosemirror-view\/dist\/index\.js$/,
    maxDelayMs: 20,
    reason:
      "DOMObserver.stop hands DOM mutations it took while stopping to flush() 20 ms later. It " +
      "stops on every view update, so a test cannot see when it does.",
  },
  {
    module: /\/src\/components\/ui\/Modal\.tsx$/,
    maxDelayMs: 0,
    reason:
      "ReturnFocus moves focus back to the opener a task after the dialog unmounts, after Headless " +
      "UI's own focus microtask, so it has to outlive the dialog. A test that ends with a dialog " +
      "open has it armed by cleanup(), after the test, where nothing can await it.",
  },
];
