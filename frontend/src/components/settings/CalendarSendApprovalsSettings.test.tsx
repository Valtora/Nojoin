import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { useNotificationStore } from "@/lib/notificationStore";
import { useServiceStatusStore } from "@/lib/serviceStatusStore";
import type { CalendarSendApproval } from "@/types";

const getCalendarSendApprovals = vi.fn();
const approveCalendarSendApproval = vi.fn();
const declineCalendarSendApproval = vi.fn();

vi.mock("@/lib/api", () => ({
  getCalendarSendApprovals: (...args: unknown[]) => getCalendarSendApprovals(...args),
  approveCalendarSendApproval: (...args: unknown[]) => approveCalendarSendApproval(...args),
  declineCalendarSendApproval: (...args: unknown[]) => declineCalendarSendApproval(...args),
}));

vi.mock("@/lib/useUserTimeZone", () => ({ useUserTimeZone: () => "Europe/London" }));

import CalendarSendApprovalsSettings from "./CalendarSendApprovalsSettings";

function request(id: number, overrides: Partial<CalendarSendApproval> = {}): CalendarSendApproval {
  return {
    id,
    created_at: "2026-11-30T09:05:00Z",
    expires_at: "2026-12-01T09:05:00Z",
    status: "pending_approval",
    client_name: "Claude",
    redirect_kind: "verified",
    verified_app: "claude",
    redirect_host: "claude.ai",
    tool: "create_calendar_event",
    action: "create",
    scope: "single",
    provider: "proton",
    calendar_name: "Work",
    sends_from: "alice@work.example",
    title: "Design review",
    event: {
      id: null,
      title: "Design review",
      is_all_day: false,
      start: { date_time: "2026-12-01T14:00:00+00:00", time_zone: "Europe/London" },
      end: { date_time: "2026-12-01T15:00:00+00:00", time_zone: "Europe/London" },
      description: "<b>Agenda</b>\n<img src=x onerror=alert(1)>",
      location: "Room 4",
    },
    recipients: [
      { email: "bob@example.org", name: "Bob Example", kind: "invitation" },
      { email: "carol@example.com", name: null, kind: "invitation" },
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
  limit: 20,
});

const messages = () =>
  useNotificationStore.getState().activeNotifications.map((notification) => notification.message);

describe("CalendarSendApprovalsSettings", () => {
  beforeEach(() => {
    getCalendarSendApprovals.mockReset();
    approveCalendarSendApproval.mockReset();
    declineCalendarSendApproval.mockReset();
    useNotificationStore.setState({ activeNotifications: [], history: [] });
    useServiceStatusStore.setState({ pendingSendApprovalIds: [], refreshHealth: vi.fn(async () => {}) });
  });

  it("shows everything the send would do before it is approved", async () => {
    getCalendarSendApprovals.mockResolvedValue(page(request(5)));
    const { container } = render(<CalendarSendApprovalsSettings />);

    const card = await screen.findByRole("article", { name: "Design review" });
    const details = within(card);
    expect(details.getByText("New invitation")).toBeTruthy();
    expect(details.getByText("1 Dec 2026, 14:00 to 15:00")).toBeTruthy();
    expect(details.getByText("Work")).toBeTruthy();
    expect(details.getByText("alice@work.example")).toBeTruthy();
    expect(details.getByText("To (2)")).toBeTruthy();
    expect(details.getByText("Bob Example")).toBeTruthy();
    expect(details.getByText("<bob@example.org>")).toBeTruthy();
    expect(details.getByText("carol@example.com")).toBeTruthy();
    expect(details.getByText("Room 4")).toBeTruthy();
    expect(details.getByText("Claude, 30 Nov 2026, 09:05")).toBeTruthy();
    expect(details.getByText("1 Dec 2026, 09:05")).toBeTruthy();
    expect(screen.getByText("1 waiting")).toBeTruthy();

    // The description is plain text: its markup shows as written and makes nothing.
    const description = details.getByText(/<b>Agenda<\/b>/);
    expect(description.textContent).toBe("<b>Agenda</b>\n<img src=x onerror=alert(1)>");
    expect(container.querySelector("b")).toBeNull();
    expect(container.querySelector("img")).toBeNull();
  });

  it("names only a verified app, and gives any other's name as its own", async () => {
    getCalendarSendApprovals.mockResolvedValue(
      page(
        request(5, { redirect_kind: "unverified", verified_app: null, redirect_host: "connector.example.net" }),
        request(4, {
          status: "declined",
          client_name: "Codex",
          redirect_kind: "local",
          verified_app: null,
          redirect_host: "127.0.0.1",
          decided_at: "2026-11-30T09:06:00Z",
        }),
      ),
    );
    render(<CalendarSendApprovalsSettings />);

    const card = within(await screen.findByRole("article", { name: "Design review" }));
    expect(card.getByText("An unverified app, 30 Nov 2026, 09:05")).toBeTruthy();
    expect(card.getByText("It gave its name as “Claude”, which any app can choose.")).toBeTruthy();
    expect(card.queryByText(/^Claude,/)).toBeNull();
    expect(
      screen.getByText("30 Nov 2026, 09:06 · An app on this computer calling itself “Codex” · Work · 2 recipients"),
    ).toBeTruthy();
  });

  it("approves a send and moves it to the earlier requests", async () => {
    getCalendarSendApprovals.mockResolvedValue(page(request(5)));
    approveCalendarSendApproval.mockResolvedValue(
      request(5, {
        status: "sent",
        completed_at: "2026-11-30T09:10:00Z",
        result_summary: "Emailed Bob Example and carol@example.com.",
      }),
    );
    useNotificationStore.getState().addNotification({
      id: "calendar-send-approval-5",
      type: "info",
      persistent: true,
      message: "Claude wants to email 2 people.",
    });
    render(<CalendarSendApprovalsSettings />);

    fireEvent.click(await screen.findByRole("button", { name: "Approve" }));

    await waitFor(() => expect(approveCalendarSendApproval).toHaveBeenCalledWith(5));
    expect(await screen.findByText("New invitation: Design review")).toBeTruthy();
    expect(screen.getByText("Sent")).toBeTruthy();
    expect(screen.getByText("Emailed Bob Example and carol@example.com.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
    expect(messages()).toEqual(["Sent: “Design review”."]);
    expect(declineCalendarSendApproval).not.toHaveBeenCalled();
  });

  it("declines a send without sending it", async () => {
    getCalendarSendApprovals.mockResolvedValue(page(request(5, { action: "cancel" })));
    declineCalendarSendApproval.mockResolvedValue(request(5, { action: "cancel", status: "declined" }));
    render(<CalendarSendApprovalsSettings />);

    expect(await screen.findByText("Cancellation")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Decline" }));

    expect(await screen.findByText("Declined")).toBeTruthy();
    expect(approveCalendarSendApproval).not.toHaveBeenCalled();
    expect(messages()).toEqual(["Declined “Design review”. Nothing was sent."]);
  });

  it("shows an answer to an invitation with its exact note, and can leave it unsent", async () => {
    const note = "<i>Running late</i>\n\nPlease start without me.";
    const answer: Partial<CalendarSendApproval> = {
      tool: "respond_to_calendar_invitation",
      action: "respond",
      note,
      recipients: [{ email: "bob@example.org", name: "Bob Example", kind: "reply" }],
      changes: [{ field: "my_response", before: "needs_action", after: "tentative" }],
    };
    getCalendarSendApprovals.mockResolvedValue(page(request(5, answer)));
    declineCalendarSendApproval.mockResolvedValue(request(5, { ...answer, status: "declined" }));
    render(<CalendarSendApprovalsSettings />);

    const card = within(await screen.findByRole("article", { name: "Design review" }));
    expect(card.getByText("Answer to invitation")).toBeTruthy();
    expect(card.getByText("Tentative")).toBeTruthy();
    expect(card.getByText("The invitation stays “Not answered” until you approve.")).toBeTruthy();
    expect(card.getByText(/Running late/).textContent).toBe(note);
    expect(card.getByText("To (1)")).toBeTruthy();
    expect(card.getByText("<bob@example.org>")).toBeTruthy();
    // The organiser's own description is not part of what would be sent.
    expect(card.queryByText("Description")).toBeNull();

    fireEvent.click(card.getByRole("button", { name: "Don't send" }));

    expect(await screen.findByText("Not approved")).toBeTruthy();
    expect(screen.getByText("Answer to invitation: Design review")).toBeTruthy();
    expect(declineCalendarSendApproval).toHaveBeenCalledWith(5);
    expect(messages()).toEqual(["Not sent. The invitation to “Design review” keeps its present answer."]);
  });

  it("keeps expired and failed requests as history, with the reason", async () => {
    getCalendarSendApprovals.mockResolvedValue(
      page(
        request(7, { status: "expired", title: "Planning", event: null }),
        request(6, {
          action: "update",
          status: "failed",
          error_message: "The event changed after the assistant asked, so this was not sent.",
        }),
      ),
    );
    render(<CalendarSendApprovalsSettings />);

    expect(await screen.findByText("Earlier requests")).toBeTruthy();
    expect(screen.getByText("New invitation: Planning")).toBeTruthy();
    expect(screen.getByText("Expired")).toBeTruthy();
    expect(screen.getByText("Update: Design review")).toBeTruthy();
    expect(screen.getByText("Not sent")).toBeTruthy();
    expect(
      screen.getByText("Reason: The event changed after the assistant asked, so this was not sent."),
    ).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
  });

  it("says when nothing is waiting, and reloads when the poll names a new request", async () => {
    getCalendarSendApprovals.mockResolvedValue(page());
    render(<CalendarSendApprovalsSettings />);

    expect(await screen.findByText("Nothing is waiting for your approval.")).toBeTruthy();

    getCalendarSendApprovals.mockResolvedValue(page(request(9)));
    useServiceStatusStore.setState({ pendingSendApprovalIds: [9] });

    expect(await screen.findByRole("button", { name: "Approve" })).toBeTruthy();
    expect(getCalendarSendApprovals).toHaveBeenCalledTimes(2);
  });

  it("reports a refused decision and reloads the list", async () => {
    getCalendarSendApprovals.mockResolvedValue(page(request(5)));
    approveCalendarSendApproval.mockRejectedValue({
      isAxiosError: true,
      response: { status: 409, data: { detail: { code: "expired", message: "This request expired." } } },
    });
    render(<CalendarSendApprovalsSettings />);

    fireEvent.click(await screen.findByRole("button", { name: "Approve" }));

    await waitFor(() => expect(messages()).toEqual(["This request expired."]));
    await waitFor(() => expect(getCalendarSendApprovals).toHaveBeenCalledTimes(2));
  });
});
