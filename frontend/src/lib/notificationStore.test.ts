import { renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  TRANSIENT_NOTIFICATION_MS,
  useNotificationStore,
  useOwnNotificationHistory,
} from "./notificationStore";
import { noteSignedIn, resetSessionForTests } from "./session";

const active = () => useNotificationStore.getState().activeNotifications;
const history = () => useNotificationStore.getState().history;
const add = useNotificationStore.getState().addNotification;

const STORAGE_KEY = "nojoin-notifications";
const ALICE = { id: 1, username: "alice", force_password_change: false };
const BOB = { id: 2, username: "bob", force_password_change: false };

describe("notificationStore", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    resetSessionForTests();
    noteSignedIn(ALICE);
    useNotificationStore.setState({ activeNotifications: [], history: [] });
  });

  afterEach(() => {
    vi.useRealTimers();
    resetSessionForTests();
  });

  it.each(["dismissToast", "removeActiveNotification"] as const)(
    "%s of a notification that is not on screen notifies no subscriber",
    (action) => {
      add({ type: "info", message: "Update available", persistent: true, id: "kept" });
      const before = useNotificationStore.getState();
      const listener = vi.fn();
      const unsubscribe = useNotificationStore.subscribe(listener);

      useNotificationStore.getState()[action]("absent");

      unsubscribe();
      expect(listener).not.toHaveBeenCalled();
      expect(useNotificationStore.getState().activeNotifications).toBe(before.activeNotifications);
    },
  );

  it("removes a transient notification after its timeout", () => {
    add({ type: "success", message: "Saved" });

    vi.advanceTimersByTime(TRANSIENT_NOTIFICATION_MS - 1);
    expect(active()).toHaveLength(1);

    vi.advanceTimersByTime(1);
    expect(active()).toHaveLength(0);
  });

  it("keeps a persistent notification until it is dismissed", () => {
    const id = add({ type: "info", message: "Update available", persistent: true });

    vi.advanceTimersByTime(TRANSIENT_NOTIFICATION_MS * 10);
    expect(active()).toHaveLength(1);

    useNotificationStore.getState().dismissToast(id);
    expect(active()).toHaveLength(0);
  });

  it("does not stack a notification whose id is already on screen", () => {
    const first = add({ id: "update-2.10.0", type: "info", message: "A", persistent: true });
    const second = add({ id: "update-2.10.0", type: "info", message: "A", persistent: true });

    expect(second).toBe(first);
    expect(active()).toHaveLength(1);
    expect(history()).toHaveLength(1);
  });

  it("gives a re-added transient its own full timeout", () => {
    const id = add({ id: "saved", type: "success", message: "Saved" });
    vi.advanceTimersByTime(TRANSIENT_NOTIFICATION_MS - 1000);
    useNotificationStore.getState().dismissToast(id);
    add({ id: "saved", type: "success", message: "Saved" });

    // The first instance's timer fires here and must leave the second alone.
    vi.advanceTimersByTime(1000);
    expect(active()).toHaveLength(1);

    vi.advanceTimersByTime(TRANSIENT_NOTIFICATION_MS);
    expect(active()).toHaveLength(0);
  });

  describe("whose history it is", () => {
    const shown = () =>
      renderHook(() => useOwnNotificationHistory()).result.current.map(({ message }) => message);
    // What a page load does: storage is read before anyone is known.
    const reload = async () => {
      resetSessionForTests();
      useNotificationStore.setState({ activeNotifications: [] });
      await useNotificationStore.persist.rehydrate();
    };

    it("keeps it for the account that signs in again", async () => {
      add({ type: "success", message: "Processed “Weekly sync”" });
      await reload();
      expect(shown()).toEqual([]);

      noteSignedIn(ALICE);
      expect(shown()).toEqual(["Processed “Weekly sync”"]);
    });

    it("removes it, and what is on screen, once another account signs in", async () => {
      add({ type: "success", message: "Processed “Weekly sync”", persistent: true });

      noteSignedIn(BOB);

      expect(shown()).toEqual([]);
      expect(active()).toEqual([]);
      expect(localStorage.getItem(STORAGE_KEY)).not.toContain("Weekly sync");
    });

    it("drops stored entries that do not say whose they are", async () => {
      const entry = { id: "a", type: "info", message: "Processed “Weekly sync”", timestamp: 1 };
      localStorage.setItem(STORAGE_KEY, JSON.stringify({ state: { history: [entry] }, version: 0 }));
      await reload();

      noteSignedIn(ALICE);
      add({ type: "info", message: "Saved" });

      expect(shown()).toEqual(["Saved"]);
      expect(localStorage.getItem(STORAGE_KEY)).not.toContain("Weekly sync");
    });

    it("lists once what two tabs notice, and twice what happens twice", async () => {
      // The same page in another tab: its own module, over the same storage.
      vi.resetModules();
      const otherTab = await import("./notificationStore");
      (await import("./session")).noteSignedIn(ALICE);
      const addThere = otherTab.useNotificationStore.getState().addNotification;
      const written = () => window.dispatchEvent(new StorageEvent("storage", { key: STORAGE_KEY }));
      const processed = { type: "success", message: "Processed “Weekly sync”" } as const;

      add(processed);
      written();
      vi.advanceTimersByTime(60_000);
      addThere(processed);
      written();
      expect(shown()).toEqual([processed.message]);

      addThere(processed);
      written();
      add(processed);
      written();
      expect(shown()).toEqual([processed.message, processed.message]);
    });

    it("follows a sign-out in another tab", () => {
      add({ type: "success", message: "Processed “Weekly sync”" });
      localStorage.setItem(STORAGE_KEY, JSON.stringify({ state: { history: [] }, version: 0 }));
      window.dispatchEvent(new StorageEvent("storage", { key: STORAGE_KEY }));

      add({ type: "info", message: "Saved" });

      expect(localStorage.getItem(STORAGE_KEY)).not.toContain("Weekly sync");
    });
  });
});
