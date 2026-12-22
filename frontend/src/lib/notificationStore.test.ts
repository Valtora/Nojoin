import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { TRANSIENT_NOTIFICATION_MS, useNotificationStore } from "./notificationStore";

const active = () => useNotificationStore.getState().activeNotifications;
const history = () => useNotificationStore.getState().history;
const add = useNotificationStore.getState().addNotification;

describe("notificationStore", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    useNotificationStore.setState({ activeNotifications: [], history: [] });
  });

  afterEach(() => {
    vi.useRealTimers();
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
});
