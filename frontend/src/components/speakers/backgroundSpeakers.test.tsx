import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import SpeakerPanel from "../SpeakerPanel";
import { panelProps, speaker } from "../transcript/transcriptTestFixtures";

const setBackground = vi.fn();
const notify = vi.fn();
vi.mock("@/lib/api", () => ({
  setSpeakersBackground: (...args: unknown[]) => setBackground(...args),
  getMergedRecordingSpeakers: vi.fn().mockResolvedValue([]),
}));
vi.mock("@/lib/notificationStore", () => ({ useNotificationStore: () => ({ addNotification: notify }) }));
vi.mock("../VoiceprintModal", () => ({ default: () => null }));
vi.mock("../people/SplitPersonModal", () => ({ default: () => null }));

beforeEach(() => {
  setBackground.mockReset().mockResolvedValue({});
  notify.mockReset();
});

// Alice Example, a television and a radio (#1204).
const speakers = () => [
  speaker("A", "Alice Example"),
  speaker("B", "Television", 2),
  speaker("C", "Radio", 3),
];

const menuItem = (speakerName: string, item: string) => {
  fireEvent.click(screen.getByRole("button", { name: `Actions for ${speakerName}` }));
  return within(screen.getByRole("menu", { name: `Actions for ${speakerName}` }))
    .getByRole("menuitem", { name: item });
};

describe("moving speakers to the background", () => {
  it("moves several speakers at once from one speaker's menu", async () => {
    const props = { ...panelProps(), speakers: speakers(), canSetBackground: true };
    render(<SpeakerPanel {...props} />);

    fireEvent.click(menuItem("Television", "Move to background..."));
    const dialog = screen.getByRole("dialog", { name: "Move speakers to the background" });
    expect(within(dialog).getByRole("checkbox", { name: "Television" })).toBeChecked();
    expect(within(dialog).getByRole("checkbox", { name: "Alice Example" })).not.toBeChecked();
    fireEvent.click(within(dialog).getByRole("checkbox", { name: "Radio" }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Move 2 speakers" }));

    await waitFor(() => expect(setBackground).toHaveBeenCalledWith("r1", ["C", "B"], true));
    await waitFor(() => expect(props.onRefresh).toHaveBeenCalled());
    expect(notify).toHaveBeenCalledWith(expect.objectContaining({ type: "success" }));
  });

  it("lists background speakers apart, with Restore", async () => {
    const props = {
      ...panelProps(),
      speakers: speakers().map((row) => row.diarization_label === "B" ? { ...row, is_background: true } : row),
      canSetBackground: true,
    };
    render(<SpeakerPanel {...props} />);

    const section = screen.getByRole("region", { name: "Background" });
    expect(within(section).getByText("Television")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Actions for Television" })).not.toBeInTheDocument();

    fireEvent.click(within(section).getByRole("button", { name: "Restore Television" }));

    await waitFor(() => expect(setBackground).toHaveBeenCalledWith("r1", ["B"], false));
  });

  it("holds the move back until the recording can take it", () => {
    render(<SpeakerPanel {...panelProps()} speakers={speakers().map((row) =>
      row.diarization_label === "B" ? { ...row, is_background: true } : row)} />);

    expect(menuItem("Radio", "Move to background...")).toHaveAttribute("aria-disabled", "true");
    expect(screen.queryByRole("button", { name: "Restore Television" })).not.toBeInTheDocument();
  });
});
