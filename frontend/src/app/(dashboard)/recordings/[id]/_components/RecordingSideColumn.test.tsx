import { fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { useNavigationStore } from "@/lib/store";
import { matchesStyleDeclaration } from "@/test/styleMarkerContracts";

import RecordingSideColumn, { RecordingSideRail } from "./RecordingSideColumn";

vi.mock("@/components/ChatPanel", () => ({
  default: () => <div data-testid="chat-panel" />,
}));

const column = (allowChat = true) =>
    <RecordingSideColumn
      allowChat={allowChat}
      speakers={<div data-testid="speaker-panel" />}
      myNotes={<div data-testid="my-notes-list" />}
      captures={<div data-testid="captures-list" />}
      meetingEdge={<div data-testid="meeting-edge" />}
      chatPanelHeight={40}
      onChatPanelHeightChange={vi.fn()}
      onNotesUpdate={vi.fn()}
      onResizeDragging={vi.fn()}
    />;

const renderColumn = (allowChat = true) => render(column(allowChat));

// Match the page's conditional rail/column mounting, driven by the real store.
function ResponsiveSideColumn({ allowChat }: { allowChat: boolean }) {
  const collapsed = useNavigationStore((state) => state.isSpeakerPanelCollapsed);
  return collapsed ? <RecordingSideRail allowChat={allowChat} showMeetingEdge /> : column(allowChat);
}

const tablist = () => screen.getByRole("tablist", { name: "Side panels" });
const tab = (name: string) => within(tablist()).getByRole("tab", { name });

describe("the side column's Speakers, Your notes, Captures and Meeting Edge tabs", () => {
  beforeEach(() => {
    useNavigationStore.setState({
      sideTab: "speakers",
      isSpeakerPanelCollapsed: false,
      isChatPanelCollapsed: false,
    });
  });

  it.each([false, true])("matches the real splitter and grip, flattening only beside selected Your notes (dark=%s)", (dark) => {
    const { container } = renderColumn();
    const handle = container.querySelector('[data-ui-resize-handle="vertical"]')!;
    const grip = handle.querySelector("[data-ui-resize-grip]")!;
    const appearance = { dark };

    expect(matchesStyleDeclaration(handle, "depth-gradient.css", "background-color",
      "var(--depth-split-fill)", appearance)).toBe(true);
    expect(matchesStyleDeclaration(grip, "depth-gradient.css", "background-color",
      "var(--control-border)", appearance)).toBe(true);
    expect(matchesStyleDeclaration(handle, "depth-gradient.css", "--depth-split-fill",
      "var(--surface-inset)", appearance)).toBe(false);

    fireEvent.click(tab("Your notes"));
    expect(tab("Your notes")).toHaveAttribute("data-ui-side-tab", "my-notes");
    expect(matchesStyleDeclaration(handle, "depth-gradient.css", "--depth-split-fill",
      "var(--surface-inset)", appearance)).toBe(true);

    fireEvent.click(tab("Speakers"));
    expect(matchesStyleDeclaration(handle, "depth-gradient.css", "--depth-split-fill",
      "var(--surface-inset)", appearance)).toBe(false);
  });

  it("opens on Speakers, with Your notes and Captures beside it, each tied to its panel", () => {
    renderColumn();

    expect(within(tablist()).getAllByRole("tab").map((each) => each.textContent)).toEqual([
      "Speakers",
      "Your notes",
      "Captures",
      "Meeting Edge",
    ]);
    expect(tab("Speakers")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("speaker-panel")).toBeVisible();
    // A panel nobody has opened is not built, but its tab still names it.
    expect(screen.queryByTestId("my-notes-list")).toBeNull();
    expect(screen.queryByTestId("captures-list")).toBeNull();
    for (const each of within(tablist()).getAllByRole("tab")) {
      const panel = document.getElementById(each.getAttribute("aria-controls") ?? "");
      expect(panel).toHaveAttribute("role", "tabpanel");
      expect(panel).toHaveAttribute("aria-labelledby", each.id);
    }
  });

  it("switches to Your notes on a click, keeping Speakers mounted, and remembers it", () => {
    renderColumn();

    fireEvent.click(tab("Your notes"));

    expect(tab("Your notes")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("my-notes-list")).toBeVisible();
    expect(screen.getByTestId("speaker-panel")).not.toBeVisible();
    expect(useNavigationStore.getState().sideTab).toBe("my-notes");

    const list = screen.getByTestId("my-notes-list");
    fireEvent.click(tab("Speakers"));
    expect(screen.getByTestId("my-notes-list")).toBe(list);
    expect(list).not.toBeVisible();
  });

  it("switches to Captures on a click, keeping the others mounted", () => {
    renderColumn();

    fireEvent.click(tab("Captures"));

    expect(tab("Captures")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("captures-list")).toBeVisible();
    expect(screen.getByTestId("speaker-panel")).not.toBeVisible();
    expect(useNavigationStore.getState().sideTab).toBe("captures");
  });

  it.each([
    ["speakers", "ArrowRight", "Your notes"],
    ["speakers", "ArrowLeft", "Meeting Edge"],
    ["my-notes", "ArrowRight", "Captures"],
    ["captures", "ArrowRight", "Meeting Edge"],
    ["meeting-edge", "ArrowRight", "Speakers"],
    ["my-notes", "Home", "Speakers"],
    ["speakers", "End", "Meeting Edge"],
  ] as const)("from %s, %s opens %s and focuses its tab", (from, key, to) => {
    useNavigationStore.setState({ sideTab: from });
    renderColumn();

    const start = within(tablist()).getAllByRole("tab").find((each) => each.tabIndex === 0)!;
    fireEvent.keyDown(start, { key });

    expect(tab(to)).toHaveAttribute("aria-selected", "true");
    expect(document.activeElement).toBe(tab(to));
    expect(within(tablist()).getAllByRole("tab").filter((each) => each.tabIndex === 0)).toEqual([tab(to)]);
  });

  // jsdom has no container queries, so this reads the rules a browser applies:
  // a label hides under 25rem on the other tabs, and only under 12rem on
  // the open one, where all are icons.
  it("keeps the open tab's label longest in a narrow column, the others their icons", () => {
    renderColumn();
    const label = (name: string) => tab(name).querySelector("span")!;
    const hidesBelow = (name: string) =>
      ["12rem", "25rem"].filter((width) => label(name).classList.contains(`@max-[${width}]:sr-only`));

    expect(hidesBelow("Speakers")).toEqual(["12rem"]);
    expect(hidesBelow("Your notes")).toEqual(["25rem"]);
    expect(hidesBelow("Captures")).toEqual(["25rem"]);
    expect(hidesBelow("Meeting Edge")).toEqual(["25rem"]);
    fireEvent.click(tab("Your notes"));
    expect(hidesBelow("Speakers")).toEqual(["25rem"]);
    expect(hidesBelow("Your notes")).toEqual(["12rem"]);
    for (const name of ["Speakers", "Your notes", "Captures", "Meeting Edge"]) {
      expect(tab(name)).toHaveAttribute("title", name);
      expect(tab(name).querySelector("svg")).toHaveAttribute("aria-hidden", "true");
    }
  });

  it("has no Tasks tab, and a remembered one opens on Speakers (#1336)", () => {
    // Tasks was a side tab before it became a main tab, so a browser may still
    // remember it.
    useNavigationStore.setState({ sideTab: "tasks" as never });
    renderColumn();

    expect(within(tablist()).getAllByRole("tab").map((item) => item.textContent)).toEqual([
      "Speakers", "Your notes", "Captures", "Meeting Edge",
    ]);
    expect(tab("Speakers")).toHaveAttribute("aria-selected", "true");
    fireEvent.keyDown(tab("Speakers"), { key: "End" });
    expect(tab("Meeting Edge")).toHaveFocus();
  });

  it("collapses both tabs together, and the bar left brings them back", () => {
    renderColumn();

    fireEvent.click(screen.getByRole("button", { name: "Collapse side panels" }));
    expect(screen.queryByRole("tablist")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Speakers, Your notes, Captures and Meeting Edge" }));

    expect(tab("Speakers")).toHaveAttribute("aria-selected", "true");
  });

  it("leaves Meeting Edge out of the collapsed bar's name where it is not shown", () => {
    useNavigationStore.setState({ isSpeakerPanelCollapsed: true });
    render(
      <RecordingSideColumn
        speakers={<div />}
        myNotes={<div />}
        captures={<div />}
        chatPanelHeight={40}
        onChatPanelHeightChange={vi.fn()}
        onNotesUpdate={vi.fn()}
        onResizeDragging={vi.fn()}
      />,
    );

    expect(screen.getByRole("button", { name: "Speakers, Your notes and Captures" })).toBeInTheDocument();
  });

  it("shows each panel's icon in the collapsed bar, with the names in its tooltip, so none is cut short", () => {
    useNavigationStore.setState({ isSpeakerPanelCollapsed: true });
    render(column(true));
    const bar = screen.getByRole("button", { name: "Speakers, Your notes, Captures and Meeting Edge" });

    // No text to truncate in a narrow column (#973).
    expect(bar).toHaveTextContent(/^$/);
    expect(bar).toHaveAttribute("title", "Speakers, Your notes, Captures and Meeting Edge");
    expect([...bar.querySelectorAll("[data-side-panel-icon]")].map((icon) => icon.getAttribute("data-side-panel-icon")))
      .toEqual(["speakers", "my-notes", "captures", "meeting-edge"]);
  });

  it("shows the tabs over Chat's bar when Chat is collapsed", () => {
    useNavigationStore.setState({ isChatPanelCollapsed: true, sideTab: "my-notes" });
    renderColumn();

    expect(screen.getByTestId("my-notes-list")).toBeVisible();
    expect(screen.getByRole("button", { name: "Chat" })).toBeInTheDocument();
  });

  it.each([
    ["Show speakers panel", "speakers"],
    ["Show your notes", "my-notes"],
    ["Show captures", "captures"],
    ["Show Meeting Edge", "meeting-edge"],
  ] as const)("opens the tab the rail's %s button names", (name, sideTab) => {
    useNavigationStore.setState({
      isSpeakerPanelCollapsed: true,
      isChatPanelCollapsed: true,
      sideTab: sideTab === "speakers" ? "my-notes" : "speakers",
    });
    render(<RecordingSideRail showMeetingEdge />);

    fireEvent.click(screen.getByRole("button", { name }));

    expect(useNavigationStore.getState()).toMatchObject({ sideTab, isSpeakerPanelCollapsed: false });
  });

  it("keeps Meeting Edge selected through collapse and reopening when Chat is unavailable", () => {
    useNavigationStore.setState({ sideTab: "meeting-edge" });
    renderColumn(false);
    expect(screen.getByTestId("meeting-edge")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Collapse side panels" }));
    expect(screen.queryByRole("tablist")).toBeNull();
    expect(screen.queryByTestId("chat-panel")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Speakers, Your notes, Captures and Meeting Edge" }));
    expect(tab("Meeting Edge")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("meeting-edge")).toBeVisible();
  });

  it.each([false, true])("focuses Meeting Edge after its rail opener is removed (Chat available=%s)", (allowChat) => {
    useNavigationStore.setState({ isSpeakerPanelCollapsed: true, isChatPanelCollapsed: true });
    render(<ResponsiveSideColumn allowChat={allowChat} />);
    const opener = screen.getByRole("button", { name: "Show Meeting Edge" });
    opener.focus();
    expect(opener).toHaveFocus();
    fireEvent.click(opener);

    expect(opener).not.toBeInTheDocument();
    expect(tab("Meeting Edge")).toHaveAttribute("aria-selected", "true");
    expect(tab("Meeting Edge")).toHaveFocus();
    expect(screen.getByTestId("meeting-edge")).toBeVisible();
    fireEvent.keyDown(tab("Meeting Edge"), { key: "ArrowLeft" });
    expect(tab("Captures")).toHaveFocus();
    expect(tab("Captures")).toHaveAttribute("aria-selected", "true");
  });
});
