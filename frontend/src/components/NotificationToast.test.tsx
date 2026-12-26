import { act, fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { useNotificationStore } from "@/lib/notificationStore";

import NotificationToast from "./NotificationToast";

const add = useNotificationStore.getState().addNotification;
const active = () => useNotificationStore.getState().activeNotifications;

describe("NotificationToast", () => {
  beforeEach(() => {
    useNotificationStore.setState({ activeNotifications: [], history: [] });
  });

  it("keeps the notification up for an action that does not dismiss", () => {
    add({
      type: "info",
      message: "Update available",
      persistent: true,
      actions: [{ label: "Go to Releases", onClick: vi.fn(), dismisses: false }],
    });
    render(<NotificationToast />);

    fireEvent.click(screen.getByRole("button", { name: "Go to Releases" }));

    expect(active()).toHaveLength(1);
  });

  it("calls onClose when the close button dismisses it", () => {
    const onClose = vi.fn();
    const onClick = vi.fn();
    add({
      type: "info",
      message: "Update available",
      persistent: true,
      actions: [{ label: "Remind Me", onClick }],
      onClose,
    });
    render(<NotificationToast />);

    fireEvent.click(screen.getByRole("button", { name: "Dismiss notification" }));

    expect(onClose).toHaveBeenCalledOnce();
    expect(onClick).not.toHaveBeenCalled();
    expect(active()).toHaveLength(0);
  });

  it("offers only its actions when one has to be chosen", () => {
    add({
      type: "warning",
      message: "Someone else changed these notes",
      persistent: true,
      mustChoose: true,
      actions: [{ label: "Keep mine", onClick: vi.fn() }],
    });
    render(<NotificationToast />);

    expect(screen.getAllByRole("button").map((button) => button.textContent)).toEqual(["Keep mine"]);
  });

  // jsdom has no layout, so these read the toast-compact classes that apply
  // only on a small screen; the real sizes were checked in a browser (#973).
  const folded = (message: string) =>
    screen.getByText(message).closest(".shadow-float")!.classList.contains("toast-compact:hidden");

  it("on a small screen shows only the newest toast, with the rest behind a button", () => {
    add({ type: "info", message: "Update available", persistent: true });
    add({ type: "warning", message: "Import did not finish", persistent: true });
    add({ type: "error", message: "Backup failed", persistent: true });
    render(<NotificationToast />);

    expect([folded("Update available"), folded("Import did not finish"), folded("Backup failed")])
      .toEqual([true, true, false]);
    const more = screen.getByRole("button", { name: "2 more notifications" });
    expect(more).toHaveAttribute("aria-expanded", "false");
    expect(more.parentElement).toHaveClass("hidden", "toast-compact:flex");

    fireEvent.click(more);
    expect([folded("Update available"), folded("Import did not finish")]).toEqual([false, false]);
    fireEvent.click(screen.getByRole("button", { name: "Show fewer" }));
    expect(folded("Update available")).toBe(true);
  });

  it("folds the older toasts away again when a newer one arrives", () => {
    add({ type: "info", message: "Update available", persistent: true });
    add({ type: "warning", message: "Import did not finish", persistent: true });
    render(<NotificationToast />);
    fireEvent.click(screen.getByRole("button", { name: "1 more notification" }));
    expect(folded("Update available")).toBe(false);

    act(() => { add({ type: "info", message: "Calendar connected", persistent: true }); });

    expect([folded("Update available"), folded("Import did not finish"), folded("Calendar connected")])
      .toEqual([true, true, false]);
    expect(screen.getByRole("button", { name: "2 more notifications" })).toBeInTheDocument();
  });

  it("offers no button for a single toast", () => {
    add({ type: "info", message: "Update available", persistent: true });
    render(<NotificationToast />);

    expect(folded("Update available")).toBe(false);
    expect(screen.queryByRole("button", { name: /more notification/ })).not.toBeInTheDocument();
  });
});
