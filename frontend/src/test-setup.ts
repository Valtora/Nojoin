import "@testing-library/jest-dom/vitest";

import { cleanup } from "@testing-library/react";
import { afterEach } from "vitest";

import { installPendingTimerCheck } from "./test/pendingTimers";
import { installRealRequestCheck } from "./test/realRequests";

// First, so that its afterAll, which reports a request sent outside any test,
// runs after every other afterAll hook (#1121). It adds no afterEach hook.
installRealRequestCheck();
// The first afterEach hook, so that it runs after every other one (#1023).
installPendingTimerCheck();

// jsdom does not implement ResizeObserver, which Headless UI anchored
// popovers require for floating positioning.
class ResizeObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}

globalThis.ResizeObserver ??= ResizeObserverStub as unknown as typeof ResizeObserver;

// Node 26 ships an experimental Web Storage API that puts an inert
// `localStorage` on globalThis unless the process was started with
// --localstorage-file. Vitest's jsdom environment skips any key globalThis
// already owns, so that placeholder blocks jsdom's own Storage from ever being
// installed, and callers such as the zustand persist middleware read
// `undefined` and throw. Substitute an in-memory Storage so the tests do not
// depend on which Node version supplies the global.
const createMemoryStorage = (): Storage => {
  const entries = new Map<string, string>();

  return {
    get length() {
      return entries.size;
    },
    clear: () => entries.clear(),
    getItem: (key: string) => entries.get(key) ?? null,
    key: (index: number) => [...entries.keys()][index] ?? null,
    removeItem: (key: string) => {
      entries.delete(key);
    },
    setItem: (key: string, value: string) => {
      entries.set(key, String(value));
    },
  } as Storage;
};

for (const key of ["localStorage", "sessionStorage"] as const) {
  Object.defineProperty(globalThis, key, {
    value: createMemoryStorage(),
    configurable: true,
    writable: true,
  });
}

afterEach(() => {
  globalThis.localStorage.clear();
  globalThis.sessionStorage.clear();
});

afterEach(() => {
  cleanup();
});
