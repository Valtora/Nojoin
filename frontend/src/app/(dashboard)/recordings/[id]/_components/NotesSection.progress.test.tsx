import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { RecordingStatus, type Recording } from "@/types";
import NotesSection from "./NotesSection";

vi.mock("@/lib/api", () => ({
  getSettings: vi.fn().mockResolvedValue({}),
  listNotesTemplates: vi.fn().mockResolvedValue([]),
}));
vi.mock("@/components/RichTextEditor", () => ({ default: () => null }));

describe("the notes tab while a long meeting's notes generate", () => {
  it("shows the step the recording's notes are on", () => {
    const recording = {
      id: "rec-1",
      status: RecordingStatus.PROCESSED,
      transcript: {
        notes: "Earlier notes",
        notes_status: "generating",
        notes_progress: "Drafting notes, part 2 of 5",
      },
    } as Recording;

    render(<NotesSection active recording={recording} isGenerating canUndo={false} canRedo={false}
      onNotesChange={vi.fn()} onGenerateNotes={vi.fn()} onFindAndReplace={vi.fn()}
      onUndo={vi.fn()} onRedo={vi.fn()} onExport={vi.fn()} />);

    expect(screen.getByRole("button", { name: "Drafting notes, part 2 of 5" })).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("Drafting notes, part 2 of 5");
  });

  it.each([
    ["view", false],
    ["edit", true],
  ] as const)("offers Generate and Cancel during processing to a sharee who can %s: %s", (access, offered) => {
    const recording = {
      id: "rec-1",
      status: RecordingStatus.PROCESSING,
      access,
      transcript: {
        notes: "",
        notes_status: "generating",
        notes_run_id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        notes_progress: "Drafting notes, part 2 of 5",
        transcript_status: "completed",
      },
    } as Recording;

    render(<NotesSection active recording={recording} inFlight isGenerating canUndo={false} canRedo={false}
      onNotesChange={vi.fn()} onGenerateNotes={vi.fn()} onCancelNotes={vi.fn()} onFindAndReplace={vi.fn()}
      onUndo={vi.fn()} onRedo={vi.fn()} onExport={vi.fn()} />);

    expect(screen.queryByRole("button", { name: "Cancel generating notes" }) !== null).toBe(offered);
    expect(screen.queryByRole("button", { name: "Drafting notes, part 2 of 5" }) !== null).toBe(offered);
    // Either way the step is read out, once.
    expect(screen.getByRole("status")).toHaveTextContent("Drafting notes, part 2 of 5");
  });

  it("gives a view-only sharee the step as a status line, with neither button, until the run ends", () => {
    const panel = (notes_status: string, notes_progress: string | null) => (
      <NotesSection active isGenerating={notes_status === "generating"} canUndo={false} canRedo={false}
        recording={{
          id: "rec-1",
          status: RecordingStatus.PROCESSED,
          access: "view",
          transcript: {
            notes: "Earlier notes",
            notes_status,
            notes_run_id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            notes_progress,
            transcript_status: "completed",
          },
        } as Recording}
        onNotesChange={vi.fn()} onGenerateNotes={vi.fn()} onCancelNotes={vi.fn()} onFindAndReplace={vi.fn()}
        onUndo={vi.fn()} onRedo={vi.fn()} onExport={vi.fn()} />
    );
    const view = render(panel("completed", null));
    // There before the run, so a screen reader hears the line arrive.
    const status = screen.getByRole("status");
    expect(status).toBeEmptyDOMElement();

    // A meeting short enough for one call reports no step.
    view.rerender(panel("generating", null));
    expect(status).toHaveTextContent("Generating notes...");
    view.rerender(panel("generating", "Drafting notes, part 2 of 5"));
    expect(status).toHaveTextContent("Drafting notes, part 2 of 5");
    expect(screen.queryByRole("button", { name: /Cancel|Generat|Drafting/ })).not.toBeInTheDocument();

    view.rerender(panel("completed", null));
    expect(screen.getByRole("status")).toBe(status);
    expect(status).toBeEmptyDOMElement();

    // A run that failed says so, and the line stays for whoever opens the page later.
    view.rerender(panel("error", null));
    expect(status).toHaveTextContent(/^Meeting notes could not be generated\.$/);
    expect(screen.queryByRole("button", { name: /Cancel|Generat|Drafting/ })).not.toBeInTheDocument();
  });

  it("says nothing of an earlier failure to a viewer while the meeting processes again", () => {
    render(<NotesSection active inFlight isGenerating={false} canUndo={false} canRedo={false}
      recording={{
        id: "rec-1",
        status: RecordingStatus.PROCESSING,
        access: "view",
        transcript: { notes: "", notes_status: "error", transcript_status: "pending" },
      } as Recording}
      onNotesChange={vi.fn()} onGenerateNotes={vi.fn()} onCancelNotes={vi.fn()} onFindAndReplace={vi.fn()}
      onUndo={vi.fn()} onRedo={vi.fn()} onExport={vi.fn()} />);

    expect(screen.getByRole("status")).toBeEmptyDOMElement();
  });
});
