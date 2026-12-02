import { join, sep } from "node:path";

/**
 * Stack formatting shared by the setup's checks, `pendingTimers.ts` and
 * `realRequests.ts`, which name the line that armed a timer or sent a request.
 */

const FRAMES_SHOWN = 6;
// Not `new URL(..., import.meta.url)`: jsdom's URL resolves it to "/".
const FRONTEND_ROOT = join(import.meta.dirname, "..", "..") + sep;
// Frames that say nothing about who called: Vitest running the test, and the
// promise plumbing between it and the test.
const RUNNER_FRAME = /node_modules\/(vitest|@vitest)\/|\(<anonymous>\)|\(node:/;

/** The `at ...` lines of a captured stack, trimmed, without `file://`. */
export function stackFrames(stack: string | undefined): string[] {
  return (stack ?? "")
    .split("\n")
    .filter((line) => line.trimStart().startsWith("at "))
    .map((line) => line.trim().replace(/file:\/\//g, ""));
}

/**
 * Frames for a failure message, indented, with paths relative to `frontend/`
 * and without Vitest's own frames. When `preferOwnCode` is set and any frame
 * lies outside `node_modules`, only those are shown.
 */
export function describeFrames(stack: string | undefined, preferOwnCode = false): string[] {
  let frames = stackFrames(stack).filter((frame) => !RUNNER_FRAME.test(frame));
  if (preferOwnCode) {
    const own = frames.filter((frame) => !frame.includes("/node_modules/"));
    if (own.length > 0) frames = own;
  }
  // Without the leading "at", which would make Vitest read these lines of
  // the message as the error's own stack.
  return frames
    .slice(0, FRAMES_SHOWN)
    .map((frame) => `    ${frame.slice("at ".length).replaceAll(FRONTEND_ROOT, "")}`);
}

/**
 * An error whose stack is `stack`'s frames, so that Vitest shows that line of
 * source rather than the hook that threw.
 */
export function errorAt(message: string, stack: string | undefined): Error {
  const error = new Error(message);
  const frames = (stack ?? "").split("\n").filter((line) => /^\s+at /.test(line));
  error.stack = [`${error.name}: ${error.message}`, ...frames].join("\n");
  return error;
}
