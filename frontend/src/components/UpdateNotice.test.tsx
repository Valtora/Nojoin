import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { StrictMode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { useNotificationStore } from "@/lib/notificationStore";
import { useServiceStatusStore } from "@/lib/serviceStatusStore";
import { useNavigationStore } from "@/lib/store";
import { useUpdateNoticeStore } from "@/lib/updateNoticeStore";
import type { UpdateNotice as UpdateNoticeData } from "@/types";

import UpdateNavItem from "./mainNav/UpdateNavItem";
import NotificationToast from "./NotificationToast";
import UpdateNotice from "./UpdateNotice";

const getUpdateNotice = vi.fn();
const dismissUpdateNotice = vi.fn();
const router = { push: vi.fn() };
const capture = { ownedRecordingId: null as string | null, status: "idle" };

vi.mock("@/lib/api", () => ({
  getUpdateNotice: (...args: unknown[]) => getUpdateNotice(...args),
  dismissUpdateNotice: (...args: unknown[]) => dismissUpdateNotice(...args),
}));
vi.mock("next/navigation", () => ({ useRouter: () => router }));
vi.mock("@/lib/capture/CaptureProvider", () => ({ useCapture: () => ({ ...capture }) }));

const answer = (overrides: Partial<UpdateNoticeData> = {}): UpdateNoticeData => ({
  is_update_available: true,
  show_toast: true,
  is_security_update: false,
  current_version: "9.1.0",
  latest_version: "9.2.0",
  ...overrides,
});

const Page = () => (
  <>
    <UpdateNotice />
    <UpdateNavItem collapsed={false} />
    <NotificationToast />
  </>
);

/** The page once the server has answered. */
async function openPage(notice: UpdateNoticeData = answer()) {
  getUpdateNotice.mockResolvedValue(notice);
  const page = render(<Page />);
  await waitFor(() => expect(useUpdateNoticeStore.getState().notice).toEqual(notice));
  return page;
}

/** What the server says at the next check. */
async function nextCheck(notice: UpdateNoticeData) {
  getUpdateNotice.mockResolvedValue(notice);
  await act(() => useUpdateNoticeStore.getState().check());
}

const toast = () => screen.queryByText(/^Nojoin .*(is available|is a security update)/);
const toastButtons = () =>
  within(toast()!.parentElement!).getAllByRole("button").map((button) => button.textContent);
const navEntry = () => screen.queryByRole("button", { name: /^Update to/ });
const press = async (name: string) => {
  await act(async () => fireEvent.click(screen.getByRole("button", { name })));
};

describe("UpdateNotice", () => {
  beforeEach(() => {
    getUpdateNotice.mockReset();
    dismissUpdateNotice.mockReset().mockResolvedValue(undefined);
    router.push.mockReset();
    capture.ownedRecordingId = null;
    capture.status = "idle";
    useUpdateNoticeStore.setState({ notice: null });
    useServiceStatusStore.setState({ backendVersion: null });
    useNotificationStore.setState({ activeNotifications: [], history: [] });
  });

  it("announces an ordinary release with its three choices", async () => {
    await openPage();

    expect(toast()).toHaveTextContent("Nojoin 9.2.0 is available. This server is running 9.1.0.");
    expect(toastButtons()).toEqual(["See what's new", "Later", "Snooze for a week"]);
    expect(useNotificationStore.getState().activeNotifications[0]).toMatchObject({
      type: "info",
      persistent: true,
    });
    expect(navEntry()).toHaveAccessibleName("Update to 9.2.0");
  });

  it("warns of a security update, true of one on the way too, and cannot be snoozed", async () => {
    await openPage(answer({ is_security_update: true }));

    expect(toast()).toHaveTextContent(
      "Nojoin 9.2.0 is a security update for this server, which is running 9.1.0. Update as soon as you can.",
    );
    expect(toastButtons()).toEqual(["See what's new", "Later"]);
    expect(useNotificationStore.getState().activeNotifications[0].type).toBe("warning");
    expect(navEntry()).toHaveAccessibleName("Update to 9.2.0: Security update");
  });

  it("shows an ordinary user, or a server that is up to date, nothing", async () => {
    await openPage(answer({ is_update_available: false, show_toast: false, latest_version: null }));

    expect(toast()).toBeNull();
    expect(navEntry()).toBeNull();
  });

  it.each([
    ["See what's new", "later"],
    ["Later", "later"],
    ["Snooze for a week", "snooze"],
    ["Dismiss notification", "later"],
  ])("saves %s as %s and keeps the navigation entry", async (name, action) => {
    await openPage();
    await press(name);

    expect(dismissUpdateNotice).toHaveBeenCalledTimes(1);
    expect(dismissUpdateNotice).toHaveBeenCalledWith(action, "9.2.0");
    expect(toast()).toBeNull();
    expect(navEntry()).toBeInTheDocument();
    if (name === "See what's new") {
      expect(router.push).toHaveBeenCalledWith("/settings/updates");
    } else {
      expect(router.push).not.toHaveBeenCalled();
    }
  });

  it("lets a page with unsaved notes ask before See what's new leaves it", async () => {
    await openPage();

    expect(screen.getByRole("button", { name: "See what's new" })).toHaveAttribute("data-leaves-page");
    expect(screen.getByRole("button", { name: "Later" })).not.toHaveAttribute("data-leaves-page");
    expect(navEntry()).toHaveAttribute("data-leaves-page");
  });

  it("reports a choice the server did not save", async () => {
    await openPage();
    dismissUpdateNotice.mockRejectedValue(new Error("offline"));
    await press("Snooze for a week");

    expect(await screen.findByText(/Could not save that choice/)).toBeInTheDocument();
  });

  it("shows the next person to sign in nothing of the last one's, even when their check fails", async () => {
    const admin = await openPage();
    expect(navEntry()).toBeInTheDocument();
    admin.unmount();

    getUpdateNotice.mockReset().mockRejectedValue(new Error("offline"));
    render(<Page />);
    expect(navEntry()).toBeNull();
    expect(toast()).toBeNull();

    await waitFor(() => expect(getUpdateNotice).toHaveBeenCalled());
    await act(async () => undefined);
    expect(navEntry()).toBeNull();
    expect(toast()).toBeNull();
  });

  it("shows one notification under strict mode's double mount", async () => {
    getUpdateNotice.mockResolvedValue(answer());
    render(<StrictMode><Page /></StrictMode>);

    await waitFor(() => expect(toast()).toBeInTheDocument());
    expect(useNotificationStore.getState().activeNotifications).toHaveLength(1);
    expect(navEntry()).toBeInTheDocument();
  });

  it("replaces the notification when a newer release comes out", async () => {
    await openPage();
    await nextCheck(answer({ latest_version: "9.2.1" }));

    expect(toast()).toHaveTextContent("Nojoin 9.2.1 is available.");
    expect(useNotificationStore.getState().activeNotifications).toHaveLength(1);
    expect(navEntry()).toHaveAccessibleName("Update to 9.2.1");
  });

  it("turns into a security notice when a check says so", async () => {
    await openPage();
    await nextCheck(answer({ is_security_update: true }));

    expect(toast()).toHaveTextContent("is a security update");
    expect(useNotificationStore.getState().activeNotifications).toHaveLength(1);
  });

  it("goes when another tab has put it off, leaving the navigation entry", async () => {
    await openPage();
    await nextCheck(answer({ show_toast: false }));

    expect(toast()).toBeNull();
    expect(navEntry()).toBeInTheDocument();
  });

  it("clears both by itself once the health poll sees the server updated", async () => {
    await openPage();
    getUpdateNotice.mockResolvedValue(
      answer({ is_update_available: false, show_toast: false, current_version: "9.2.0" }),
    );
    act(() => useServiceStatusStore.setState({ backendVersion: "9.1.0" }));
    expect(getUpdateNotice).toHaveBeenCalledTimes(1);

    await act(async () => useServiceStatusStore.setState({ backendVersion: "9.2.0" }));

    await waitFor(() => expect(navEntry()).toBeNull());
    expect(toast()).toBeNull();
    expect(getUpdateNotice).toHaveBeenCalledTimes(2);
  });

  it.each([
    ["starting", null],
    ["recording", "rec-1"],
    ["paused", "rec-1"],
    ["finalizing", "rec-1"],
  ])("waits for a capture that is %s to end", async (status, ownedRecordingId) => {
    capture.status = status;
    capture.ownedRecordingId = ownedRecordingId;
    const page = await openPage();

    expect(toast()).toBeNull();
    expect(navEntry()).toBeInTheDocument();

    capture.status = "idle";
    capture.ownedRecordingId = null;
    page.rerender(<Page />);
    expect(toast()).toBeInTheDocument();
  });

  it("steps aside when a capture starts under it, without counting as put off", async () => {
    const page = await openPage();
    capture.status = "starting";
    page.rerender(<Page />);
    expect(toast()).toBeNull();
    expect(dismissUpdateNotice).not.toHaveBeenCalled();

    capture.status = "idle";
    page.rerender(<Page />);
    expect(toast()).toBeInTheDocument();
  });

  it("does not wait for a paused capture this tab no longer holds", async () => {
    capture.status = "paused";
    await openPage();

    expect(toast()).toBeInTheDocument();
  });
});

describe("UpdateNavItem", () => {
  beforeEach(() => {
    router.push.mockReset();
    useNavigationStore.setState({ isMobileNavOpen: true });
  });

  it("opens Settings > Updates and closes the phone's drawer", () => {
    useUpdateNoticeStore.setState({ notice: answer({ show_toast: false }) });
    render(<UpdateNavItem collapsed={false} />);
    fireEvent.click(navEntry()!);

    expect(router.push).toHaveBeenCalledWith("/settings/updates");
    expect(useNavigationStore.getState().isMobileNavOpen).toBe(false);
  });

  it.each([
    [false, "Update to 9.2.0"],
    [true, "Update to 9.2.0: Security update"],
  ])("says it in a tooltip when the rail is collapsed (security: %s)", (isSecurity, title) => {
    useUpdateNoticeStore.setState({ notice: answer({ is_security_update: isSecurity }) });
    render(<UpdateNavItem collapsed />);

    expect(screen.getByRole("button", { name: title })).toHaveAttribute("title", title);
  });
});
