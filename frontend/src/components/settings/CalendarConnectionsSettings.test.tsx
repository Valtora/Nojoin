import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, within } from "@testing-library/react";

import type { CalendarOverview } from "@/types";

const context = { isAdmin: false };
vi.mock("./SettingsProvider", () => ({
  useSettingsContext: () => context,
}));

// The address the card renders at; a sign-in comes back with its outcome in the
// query string.
const navigation = { search: new URLSearchParams(), replace: vi.fn() };
vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: navigation.replace, push: vi.fn() }),
  usePathname: () => "/settings/integrations",
  useSearchParams: () => navigation.search,
}));

const unconfigured: CalendarOverview = {
  providers: [
    { provider: "google", configured: false },
    { provider: "microsoft", configured: false },
  ] as CalendarOverview["providers"],
  connections: [],
};

vi.mock("@/lib/api", () => ({
  getCalendarOverview: vi.fn(async () => unconfigured),
  disconnectCalendarConnection: vi.fn(),
  startCalendarAuthorisation: vi.fn(),
  syncCalendarConnection: vi.fn(),
  updateCalendarColor: vi.fn(),
  updateCalendarSelection: vi.fn(),
}));

import {
  getCalendarOverview,
  startCalendarAuthorisation,
  syncCalendarConnection,
} from "@/lib/api";
import CalendarConnectionsSettings from "./CalendarConnectionsSettings";

beforeEach(() => {
  context.isAdmin = false;
  navigation.search = new URLSearchParams();
  navigation.replace.mockClear();
});

describe("CalendarConnectionsSettings with no providers set up", () => {
  it("points an administrator at the credentials", async () => {
    context.isAdmin = true;
    render(<CalendarConnectionsSettings />);

    const link = await screen.findByRole("link", { name: "Add app credentials" });
    expect(link.getAttribute("href")).toBe("#integrations-calendar-providers");
    expect(screen.queryByText(/Ask an administrator/)).toBeNull();
  });

  it("tells everyone else who can set it up", async () => {
    render(<CalendarConnectionsSettings />);

    expect(await screen.findByText(/Ask an administrator to add it/)).toBeTruthy();
    expect(screen.queryByRole("link", { name: "Add app credentials" })).toBeNull();
  });
});

describe("CalendarConnectionsSettings with a connection", () => {
  const connection = {
    id: 3,
    provider: "google",
    email: "alice@example.com",
    sync_status: "success",
    selected_calendar_count: 0,
    push_active: false,
    calendars: [],
  } as unknown as CalendarOverview["connections"][number];

  // Chrome moves focus from a disabled button to the page body (#614). The
  // other actions on the connection are disabled outright: they never had it.
  it("keeps focus on Sync now while it syncs", async () => {
    vi.mocked(getCalendarOverview).mockResolvedValueOnce({
      ...unconfigured,
      connections: [connection],
    });
    let answer: (value: typeof connection) => void = () => undefined;
    vi.mocked(syncCalendarConnection).mockImplementationOnce(
      () => new Promise((resolve) => (answer = resolve)),
    );
    render(<CalendarConnectionsSettings />);
    const sync = await screen.findByRole("button", { name: "Sync now" });
    sync.focus();

    fireEvent.click(sync);

    expect(sync).toBeEnabled();
    expect(sync).toHaveAttribute("aria-busy", "true");
    expect(sync).toHaveFocus();
    expect(screen.getByRole("button", { name: "Disconnect" })).toBeDisabled();
    fireEvent.click(sync);
    expect(syncCalendarConnection).toHaveBeenCalledTimes(1);

    await act(async () => answer(connection));
    expect(sync).not.toHaveAttribute("aria-busy");
    expect(sync).toHaveFocus();
  });
});

describe("CalendarConnectionsSettings after a sign-in fails", () => {
  it("says why Google refused the calendars, with the Workspace hint", async () => {
    navigation.search = new URLSearchParams(
      "calendar=error&provider=google&reason=forbidden",
    );
    render(<CalendarConnectionsSettings />);

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Could not connect Google Calendar");
    expect(alert).toHaveTextContent(
      "Google refused Nojoin access to this account's calendars.",
    );
    expect(alert).toHaveTextContent(
      "an administrator may have turned Calendar off for you, or restricted third-party apps' access to the Calendar API, in the Google Admin console.",
    );
    expect(alert).toHaveTextContent("Reason given by Google: forbidden");
    expect(navigation.replace).toHaveBeenCalledWith("/settings/integrations", {
      scroll: false,
    });
  });

  it("says why Microsoft refused the calendars", async () => {
    navigation.search = new URLSearchParams(
      "calendar=error&provider=microsoft&reason=ErrorAccessDenied",
    );
    render(<CalendarConnectionsSettings />);

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Could not connect Outlook Calendar");
    expect(alert).toHaveTextContent(
      "Microsoft refused Nojoin access to this account's calendars.",
    );
    expect(alert).toHaveTextContent("Reason given by Microsoft: ErrorAccessDenied");
  });

  it("stays until dismissed", async () => {
    navigation.search = new URLSearchParams("calendar=error&provider=google");
    render(<CalendarConnectionsSettings />);

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Something went wrong while connecting.");
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("shows nothing after a successful sign-in", async () => {
    navigation.search = new URLSearchParams("calendar=success&provider=google");
    render(<CalendarConnectionsSettings />);

    await screen.findByText(/Ask an administrator to add it/);
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

describe("CalendarConnectionsSettings with a Proton account syncing", () => {
  it("shows the account as syncing with its progress", async () => {
    vi.mocked(getCalendarOverview).mockResolvedValueOnce({
      providers: [{ provider: "proton", display_name: "Proton", configured: true }],
      connections: [
        {
          id: 4,
          provider: "proton",
          email: "alice@example.com",
          sync_status: "syncing",
          sync_progress_done: 2,
          sync_progress_total: 8,
          selected_calendar_count: 1,
          push_active: false,
          calendars: [],
        },
      ],
    } as CalendarOverview);
    render(<CalendarConnectionsSettings />);

    expect(await screen.findByText("Syncing events: 2 of 8 steps")).toBeTruthy();
    expect(screen.getByText(/^Syncing\./)).toBeTruthy();
    expect(screen.getByText("Unofficial")).toBeTruthy();
  });
});

describe("CalendarConnectionsSettings shows what is connected", () => {
  type Connection = CalendarOverview["connections"][number];

  const providers = [
    { provider: "google", display_name: "Google", configured: true },
    { provider: "microsoft", display_name: "Microsoft", configured: true },
    { provider: "proton", display_name: "Proton", configured: true },
  ] as CalendarOverview["providers"];

  let nextId = 10;
  const account = (overrides: Partial<Connection> = {}): Connection =>
    ({
      id: nextId++,
      provider: "google",
      email: "alice@example.com",
      sync_status: "success",
      last_synced_at: new Date(Date.now() - 4 * 60_000).toISOString(),
      selected_calendar_count: 1,
      push_active: false,
      calendars: [],
      ...overrides,
    }) as Connection;

  const show = async (connections: Connection[]) => {
    vi.mocked(getCalendarOverview).mockResolvedValueOnce({ providers, connections });
    render(<CalendarConnectionsSettings />);
    await screen.findAllByRole("button", { name: "Sync now" });
  };

  // A provider row or an account card, found by its heading.
  const cell = (heading: string) =>
    screen.getByText(heading).closest(".settings-cell") as HTMLElement;

  afterEach(() => {
    vi.useRealTimers();
  });

  it("marks a provider connected and offers another account", async () => {
    await show([account()]);

    const google = within(cell("Google Calendar"));
    expect(google.getByText("Connected").className).toContain("status-success");
    expect(google.getByRole("button", { name: "Connect another" })).toBeEnabled();

    const outlook = within(cell("Outlook Calendar"));
    expect(outlook.queryByText("Connected")).toBeNull();
    expect(outlook.getByRole("button", { name: "Connect" })).toBeEnabled();
  });

  it("counts a provider's accounts", async () => {
    await show([
      account(),
      account({ email: "alice.work@example.com" }),
      account({ provider: "proton", email: "alice@proton.example" }),
    ]);

    expect(within(cell("Google Calendar")).getByText("2 connected")).toBeTruthy();
    const proton = within(cell("Proton Calendar"));
    expect(proton.getByText("Unofficial")).toBeTruthy();
    expect(proton.getByText("Connected")).toBeTruthy();
    expect(proton.getByRole("button", { name: "Connect another" })).toBeTruthy();
  });

  it("warns on the provider and the account when a sign-in needs renewing", async () => {
    await show([
      account(),
      account({ email: "alice.work@example.com", sync_status: "reauthorisation_required" }),
    ]);

    const row = within(cell("Google Calendar"));
    expect(row.getByText("Reconnect required").className).toContain("status-warning");
    expect(row.queryByText(/connected$/i)).toBeNull();

    const expired = within(cell("alice.work@example.com"));
    expect(expired.getByText("Reconnect required").className).toContain("status-warning");
    expect(expired.queryByText("Connected")).toBeNull();
    // The badge says it; the description does not repeat it, and the
    // 15-minute sync skips the account until it is reconnected.
    expect(expired.getByText("Last synced 4 minutes ago. 1 calendar selected.")).toBeTruthy();

    const fine = within(cell("alice@example.com"));
    expect(fine.getByText("Connected").className).toContain("status-success");
    expect(fine.queryByRole("button", { name: "Reconnect" })).toBeNull();
  });

  it("reconnects a Google account through its sign-in", async () => {
    vi.mocked(startCalendarAuthorisation).mockImplementationOnce(
      () => new Promise(() => undefined),
    );
    await show([account({ sync_status: "reauthorisation_required" })]);

    const reconnect = within(cell("alice@example.com")).getByRole("button", {
      name: "Reconnect",
    });
    fireEvent.click(reconnect);

    expect(startCalendarAuthorisation).toHaveBeenCalledWith("google");
    expect(reconnect).toHaveAttribute("aria-busy", "true");
  });

  it("says when the account last synced and how often it syncs", async () => {
    await show([account()]);

    const card = within(cell("alice@example.com"));
    expect(card.getByText("Connected").className).toContain("status-success");
    expect(
      card.getByText(
        "Up to date. Last synced 4 minutes ago. Syncs every 15 minutes. 1 calendar selected.",
      ),
    ).toBeTruthy();
  });

  it("says an account that has never synced has not", async () => {
    await show([account({ last_synced_at: null, sync_status: "idle" })]);

    expect(
      screen.getByText("Idle. Not synced yet. Syncs every 15 minutes. 1 calendar selected."),
    ).toBeTruthy();
  });

  it("leaves out the 15-minute sync for an account on live sync", async () => {
    await show([account({ push_active: true })]);

    const card = within(cell("alice@example.com"));
    expect(card.getByText("Live sync")).toBeTruthy();
    expect(
      card.getByText("Up to date. Last synced 4 minutes ago. 1 calendar selected."),
    ).toBeTruthy();
    expect(card.queryByText(/Syncs every 15 minutes/)).toBeNull();
  });

  it("keeps the time since the last sync current, reading server time as UTC", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval", "Date"] });
    vi.setSystemTime(new Date("2026-11-28T10:04:00Z"));
    // The API's zone-less date-times are UTC.
    await show([account({ last_synced_at: "2026-11-28T10:00:00" })]);
    expect(await screen.findByText(/Last synced 4 minutes ago\./)).toBeTruthy();

    act(() => {
      vi.advanceTimersByTime(60_000);
    });

    expect(screen.getByText(/Last synced 5 minutes ago\./)).toBeTruthy();
  });
});
