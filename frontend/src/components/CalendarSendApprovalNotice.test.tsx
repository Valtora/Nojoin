import { act, fireEvent, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { useNotificationStore } from "@/lib/notificationStore";
import { useServiceStatusStore } from "@/lib/serviceStatusStore";
import { renderWithProviders, waitFor } from "@/test/renderWithProviders";
import type { CalendarSendApproval } from "@/types";

const getCalendarSendApprovals = vi.fn();
const routerPush = vi.fn();

vi.mock("@/lib/api", () => ({
  getCalendarSendApprovals: (...args: unknown[]) => getCalendarSendApprovals(...args),
}));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush }),
}));

import CalendarSendApprovalNotice from "./CalendarSendApprovalNotice";
import NotificationToast from "./NotificationToast";

function request(id: number, overrides: Partial<CalendarSendApproval> = {}): CalendarSendApproval {
  return {
    id,
    created_at: "2026-11-30T09:00:00Z",
    expires_at: "2026-12-01T09:00:00Z",
    status: "pending_approval",
    client_name: "Claude",
    redirect_kind: "verified",
    verified_app: "claude",
    redirect_host: "claude.ai",
    tool: "create_calendar_event",
    action: "create",
    calendar_name: "Work",
    sends_from: "alice@work.example",
    title: "Design review",
    event: null,
    recipients: [
      { email: "bob@example.org", name: "Bob Example", kind: "invitation" },
      { email: "carol@example.com", name: "Carol Example", kind: "invitation" },
    ],
    changes: [],
    warnings: [],
    ...overrides,
  };
}

const page = (...items: CalendarSendApproval[]) => ({
  items,
  total: items.length,
  pending: items.filter((item) => item.status === "pending_approval").length,
  skip: 0,
  limit: 50,
});

const active = () => useNotificationStore.getState().activeNotifications;

const waiting = (...ids: number[]) =>
  act(() => {
    useServiceStatusStore.setState({ pendingSendApprovalIds: ids });
  });

describe("CalendarSendApprovalNotice", () => {
  beforeEach(() => {
    getCalendarSendApprovals.mockReset();
    routerPush.mockReset();
    useNotificationStore.setState({ activeNotifications: [], history: [] });
    useServiceStatusStore.setState({ pendingSendApprovalIds: [] });
    window.sessionStorage.clear();
  });

  it("raises a persistent notification with Review for a request that waits", async () => {
    getCalendarSendApprovals.mockResolvedValue(page(request(5)));
    renderWithProviders(
      <>
        <CalendarSendApprovalNotice />
        <NotificationToast />
      </>,
    );
    expect(getCalendarSendApprovals).not.toHaveBeenCalled();

    waiting(5);

    const review = await screen.findByRole("button", { name: "Review" });
    // A page with notes not saved yet asks before a control so marked leaves it.
    expect(review).toHaveAttribute("data-leaves-page");
    fireEvent.click(review);
    expect(routerPush).toHaveBeenCalledWith("/settings/integrations#integrations-send-approvals");
    expect(active()).toHaveLength(0);
  });

  it("says who asked, whom it emails and about what", async () => {
    getCalendarSendApprovals.mockResolvedValue(
      page(
        request(5),
        request(6, {
          action: "cancel",
          client_name: null,
          redirect_kind: "local",
          verified_app: null,
          redirect_host: "127.0.0.1",
          recipients: [{ email: "bob@example.org", kind: "cancellation" }],
        }),
        request(7, { action: "respond", recipients: [{ email: "bob@example.org", name: "Bob Example", kind: "reply" }] }),
      ),
    );
    renderWithProviders(<CalendarSendApprovalNotice />);

    waiting(7, 6, 5);

    await waitFor(() => expect(active()).toHaveLength(3));
    expect(active().map((notification) => notification.message)).toEqual([
      "Claude wants to email 2 people an invitation to “Design review”. Nothing is sent until you approve it.",
      "An app on this computer wants to email bob@example.org a cancellation of “Design review”. Nothing is sent until you approve it.",
      "Claude wants to email Bob Example your answer and a note about “Design review”. Nothing is sent until you approve it.",
    ]);
    expect(active().every((notification) => notification.persistent)).toBe(true);
  });

  it("names only a verified app, and gives any other's name as its own", async () => {
    getCalendarSendApprovals.mockResolvedValue(
      page(request(5, { redirect_kind: "unverified", verified_app: null, redirect_host: "connector.example.net" })),
    );
    renderWithProviders(<CalendarSendApprovalNotice />);

    waiting(5);

    await waitFor(() => expect(active()).toHaveLength(1));
    expect(active()[0].message).toBe(
      "An unverified app calling itself “Claude” wants to email 2 people an invitation to “Design review”. Nothing is sent until you approve it.",
    );
  });

  it("raises each request once and takes it away once it stops waiting", async () => {
    getCalendarSendApprovals.mockResolvedValue(page(request(5)));
    renderWithProviders(<CalendarSendApprovalNotice />);

    waiting(5);
    await waitFor(() => expect(active()).toHaveLength(1));
    getCalendarSendApprovals.mockResolvedValue(page(request(7), request(5)));
    waiting(7, 5);
    await waitFor(() => expect(active()).toHaveLength(2));
    waiting(7);

    await waitFor(() => expect(active().map((notification) => notification.id)).toEqual(["calendar-send-approval-7"]));
    expect(getCalendarSendApprovals).toHaveBeenCalledTimes(2);
  });

  it("keeps a closed notification closed and skips a request already decided", async () => {
    getCalendarSendApprovals.mockResolvedValue(page(request(5), request(8, { status: "sent" })));
    const { unmount } = renderWithProviders(<CalendarSendApprovalNotice />);

    waiting(5, 8);
    await waitFor(() => expect(active()).toHaveLength(1));
    act(() => {
      active()[0].onClose?.();
      useNotificationStore.getState().dismissToast("calendar-send-approval-5");
    });
    unmount();

    // A reload: the same request is still waiting, and stays closed.
    renderWithProviders(<CalendarSendApprovalNotice />);
    await waitFor(() => expect(getCalendarSendApprovals).toHaveBeenCalledTimes(2));
    expect(getCalendarSendApprovals).toHaveBeenLastCalledWith({ limit: 50 });
    expect(active()).toHaveLength(0);
  });
});
