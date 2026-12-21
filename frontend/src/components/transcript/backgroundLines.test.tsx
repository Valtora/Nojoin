import { fireEvent, screen, within } from "@testing-library/react";
import type { ComponentProps } from "react";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";

import TranscriptView from "@/components/TranscriptView";
import { fillMarkerViolations, renderWithFillContract as render } from "@/test/fillMarkerContracts";
import type { TranscriptSegment } from "@/types";

vi.mock("@/lib/notificationStore", () => ({
  useNotificationStore: () => ({ addNotification: vi.fn() }),
}));

const originalScrollIntoView = Element.prototype.scrollIntoView;
beforeAll(() => {
  Element.prototype.scrollIntoView = vi.fn();
});
afterAll(() => {
  Element.prototype.scrollIntoView = originalScrollIntoView;
});

// Alice Example talks over a television (#1204).
const SEGMENTS: TranscriptSegment[] = [
  { id: "u0", speaker: "SPEAKER_00", start: 0, end: 4, text: "We agreed the budget.", revision: 1 },
  { id: "u1", speaker: "SPEAKER_01", start: 4, end: 6, text: "Heavy rain tonight.", revision: 1, background: true },
  { id: "u2", speaker: "SPEAKER_00", start: 6, end: 10, text: "Bob will send the figures.", revision: 1 },
];

function renderView(overrides: Partial<ComponentProps<typeof TranscriptView>> = {}) {
  const props: ComponentProps<typeof TranscriptView> = {
    recordingId: "rec-1",
    segments: SEGMENTS,
    currentTime: -1,
    onPlaySegment: vi.fn(),
    isPlaying: false,
    onPause: vi.fn(),
    onResume: vi.fn(),
    speakerMap: { SPEAKER_00: "Alice Example", SPEAKER_01: "Television" },
    speakers: [],
    globalSpeakers: [],
    onRenameSpeaker: vi.fn(),
    onUpdateSegmentSpeaker: vi.fn(),
    onUpdateSegmentText: vi.fn(),
    onFindAndReplace: vi.fn(),
    speakerColors: { SPEAKER_00: "orange", SPEAKER_01: "blue" },
    onUndo: vi.fn(),
    onRedo: vi.fn(),
    canUndo: false,
    canRedo: false,
    onExport: vi.fn(),
    ...overrides,
  };
  const view = render(<TranscriptView {...props} />);
  return { props, view };
}

const lineMenu = (name: string) => {
  fireEvent.click(screen.getByRole("button", { name }));
  return screen.getByRole("menu");
};

describe("background lines in the transcript", () => {
  it("are left out until Show background is on, then shown dimmed and badged", () => {
    renderView();

    expect(screen.queryByText("Heavy rain tonight.")).not.toBeInTheDocument();
    expect(screen.getByText("We agreed the budget.")).toBeInTheDocument();
    const toggle = screen.getByRole("button", { name: "Show background" });
    expect(toggle).toHaveAttribute("aria-pressed", "false");
    expect(fillMarkerViolations(document.body)).toEqual([]);

    fireEvent.click(toggle);

    expect(toggle).toHaveAttribute("aria-pressed", "true");
    expect(fillMarkerViolations(document.body)).toEqual([]);
    const text = screen.getByText("Heavy rain tonight.");
    const line = text.parentElement?.closest("[data-segment-id]") as HTMLElement;
    expect(line).not.toBeNull();
    expect(within(line).getByText("Background")).toBeInTheDocument();
    expect(text.closest("[data-ui-reading='bubble']")).toHaveClass("opacity-60");

    fireEvent.click(toggle);

    expect(toggle).toHaveAttribute("aria-pressed", "false");
    expect(screen.queryByText("Heavy rain tonight.")).not.toBeInTheDocument();
    expect(fillMarkerViolations(document.body)).toEqual([]);
  });

  it("offers no toggle when nothing is in the background", () => {
    renderView({ segments: SEGMENTS.map((segment) => ({ ...segment, background: false })) });

    expect(screen.queryByRole("button", { name: "Show background" })).not.toBeInTheDocument();
    expect(screen.getByText("Heavy rain tonight.")).toBeInTheDocument();
  });

  it("says so when every line is in the background", () => {
    renderView({ segments: SEGMENTS.map((segment) => ({ ...segment, background: true })) });

    expect(screen.getByText("Every line is in the background.")).toBeInTheDocument();
  });

  it("moves a line to the background and restores one from its menu", async () => {
    const onSetLineBackground = vi.fn().mockResolvedValue(true);
    renderView({ onSetLineBackground });

    fireEvent.click(within(lineMenu("Actions for Alice Example's line at 00:00"))
      .getByRole("menuitem", { name: "Move to background" }));
    expect(onSetLineBackground).toHaveBeenLastCalledWith(expect.objectContaining({ id: "u0" }), true);

    fireEvent.click(screen.getByRole("button", { name: "Show background" }));
    const menu = lineMenu("Actions for Television's line at 00:04");
    expect(within(menu).queryByRole("menuitem", { name: "Move to background" })).not.toBeInTheDocument();
    fireEvent.click(within(menu).getByRole("menuitem", { name: "Restore" }));
    expect(onSetLineBackground).toHaveBeenLastCalledWith(expect.objectContaining({ id: "u1" }), false);
  });

  it("offers neither move where lines cannot take one", () => {
    renderView({ onSetLineBackground: vi.fn(), readOnly: true });

    const menu = lineMenu("Actions for Alice Example's line at 00:00");
    expect(within(menu).queryByRole("menuitem", { name: "Move to background" })).not.toBeInTheDocument();
  });
});
