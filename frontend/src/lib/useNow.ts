import { useSyncExternalStore } from "react";

/** How often the shared clock moves on while anything reads it. */
export const NOW_TICK_MS = 30_000;

const listeners = new Set<() => void>();
let now = 0;
let timer: ReturnType<typeof setInterval> | null = null;

function tick() {
  now = Date.now();
  listeners.forEach((listener) => listener());
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  if (timer === null) {
    // React reads the snapshot again once subscribed, so a value left over
    // from the last time anything watched the clock is replaced at once.
    now = Date.now();
    timer = setInterval(tick, NOW_TICK_MS);
  }
  return () => {
    listeners.delete(listener);
    if (listeners.size === 0 && timer !== null) {
      clearInterval(timer);
      timer = null;
    }
  };
}

function getSnapshot() {
  if (now === 0) {
    now = Date.now();
  }
  return now;
}

const getServerSnapshot = () => 0;

/**
 * The current time in milliseconds, moved on every `NOW_TICK_MS` while a
 * component reads it, for text such as "4 minutes ago" that has to keep up
 * without a re-fetch. One timer serves every reader and stops with the last.
 *
 * Read through useSyncExternalStore, so a component re-renders on the tick
 * without an effect that sets state, and render never calls `Date.now()`
 * itself. The server snapshot is 0: gate anything that shows it on data the
 * client fetched, or on `useHydrated`.
 */
export function useNow(): number {
  return useSyncExternalStore(subscribe, getSnapshot, getServerSnapshot);
}
