import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { RecordingStatus, type Recording } from "@/types";
import NotesSection from "./NotesSection";

vi.mock("@/components/NotesView", () => ({ default: () => <div>Finished notes editor</div> }));

describe("generated notes eligibility", () => {
  it("keeps retained generated notes readable without editing or regeneration during processing", async () => {
    const onNotesChange = vi.fn();
    const onGenerateNotes = vi.fn().mockResolvedValue(undefined);
    const recording = { id: "rec-1", status: RecordingStatus.PROCESSING,
      transcript: { notes: "Old generated notes", notes_stale_documents: true } } as Recording;
    render(<NotesSection active recording={recording} inFlight
      isGenerating={false} canUndo={false} canRedo={false} onNotesChange={onNotesChange}
      onGenerateNotes={onGenerateNotes} onFindAndReplace={vi.fn()} onUndo={vi.fn()} onRedo={vi.fn()} onExport={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("Old generated notes")).toBeInTheDocument());
    expect(screen.getByText("Old generated notes").closest("[contenteditable]")).toHaveAttribute("contenteditable", "false");
    expect(screen.queryByRole("button", { name: /Regenerate/ })).not.toBeInTheDocument();
    expect(onNotesChange).not.toHaveBeenCalled();
    expect(onGenerateNotes).not.toHaveBeenCalled();
  });

  it.each([
    ["a recording that used word settling is reprocessed", true],
    ["a failed recording is retried", false],
  ])("keeps the notes readable while %s", async (_, settling_required) => {
    // Either keeps the notes until it writes new ones, and has no retained
    // publication to read them from (#1297, #1309).
    const recording = { id: "rec-1", status: RecordingStatus.PROCESSING,
      transcript: { notes: "Old generated notes", settling_required,
        transcript_status: "pending" } } as Recording;
    render(<NotesSection active recording={recording} inFlight
      isGenerating={false} canUndo={false} canRedo={false} onNotesChange={vi.fn()}
      onGenerateNotes={vi.fn()} onFindAndReplace={vi.fn()} onUndo={vi.fn()} onRedo={vi.fn()} onExport={vi.fn()} />);

    await waitFor(() => expect(screen.getByText("Old generated notes")).toBeInTheDocument());
    expect(screen.getByText("Old generated notes").closest("[contenteditable]")).toHaveAttribute("contenteditable", "false");
    expect(screen.queryByText(/Meeting notes will be available once processing finishes/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Generate|Regenerate/ })).not.toBeInTheDocument();
  });

  it.each([
    RecordingStatus.PAUSED,
    RecordingStatus.UPLOADING,
    RecordingStatus.QUEUED,
    RecordingStatus.PROCESSING,
  ])("keeps stale-note regeneration unavailable in %s until processing finishes", async (status) => {
    const recording = {
      id: "rec-1", status,
      transcript: { notes: "Old generated notes", notes_stale_documents: true },
    } as Recording;
    const onGenerateNotes = vi.fn().mockResolvedValue(undefined);
    const panel = (inFlight: boolean) => (
      <NotesSection active recording={{ ...recording, status: inFlight ? status : RecordingStatus.PROCESSED }}
        inFlight={inFlight} canExport={!inFlight} isGenerating={false} canUndo={false} canRedo={false}
        onNotesChange={vi.fn()} onGenerateNotes={onGenerateNotes} onFindAndReplace={vi.fn()}
        onUndo={vi.fn()} onRedo={vi.fn()} onExport={vi.fn()} />
    );
    const view = render(panel(true));
    expect(await screen.findByText("Old generated notes")).toBeInTheDocument();
    expect(screen.getByText("Old generated notes").closest("[contenteditable]")).toHaveAttribute("contenteditable", "false");
    expect(screen.queryByRole("button", { name: "Regenerate" })).not.toBeInTheDocument();
    expect(screen.queryByText("Finished notes editor")).not.toBeInTheDocument();
    expect(onGenerateNotes).not.toHaveBeenCalled();

    view.rerender(panel(false));
    fireEvent.click(screen.getByRole("button", { name: "Regenerate" }));
    expect(onGenerateNotes).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Finished notes editor")).toBeInTheDocument();
  });

  it("shows typed notes that are not saved yet, until they are", async () => {
    const recording = (status: RecordingStatus) =>
      ({ id: "rec-1", status, transcript: { notes: "Old notes" } }) as Recording;
    const panel = (inFlight: boolean, waitingNotes: string | null) => (
      <NotesSection active recording={recording(inFlight ? RecordingStatus.PROCESSING : RecordingStatus.PROCESSED)}
        inFlight={inFlight} waitingNotes={waitingNotes} isGenerating={false} canUndo={false} canRedo={false}
        onNotesChange={vi.fn()} onGenerateNotes={vi.fn()} onFindAndReplace={vi.fn()}
        onUndo={vi.fn()} onRedo={vi.fn()} onExport={vi.fn()} />
    );
    // The editor has its own copy of what waits while notes are generated.
    const view = render(panel(false, "Typed just now"));
    expect(screen.getByText("Finished notes editor")).toBeInTheDocument();

    view.rerender(panel(true, "Typed just now"));
    expect(await screen.findByText("Typed just now")).toBeInTheDocument();
    // An editor opened now would hold the older notes, and take their place.
    view.rerender(panel(false, "Typed just now"));
    expect(screen.queryByText("Finished notes editor")).not.toBeInTheDocument();

    view.rerender(panel(false, null));
    expect(screen.getByText("Finished notes editor")).toBeInTheDocument();
  });

  it("says the notes are still to come while a meeting without any is processed", () => {
    const recording = { id: "rec-1", status: RecordingStatus.PROCESSING,
      transcript: { transcript_status: "pending" } } as Recording;
    render(<NotesSection active recording={recording} inFlight
      isGenerating={false} canUndo={false} canRedo={false} onNotesChange={vi.fn()}
      onGenerateNotes={vi.fn()} onFindAndReplace={vi.fn()} onUndo={vi.fn()} onRedo={vi.fn()} onExport={vi.fn()} />);

    expect(screen.getByText(/Meeting notes will be available once processing finishes/)).toBeInTheDocument();
  });

  it("offers one regenerate after speakers or lines move to the background", () => {
    const onGenerateNotes = vi.fn().mockResolvedValue(undefined);
    const recording = (stale: { documents?: boolean; background?: boolean }) => ({
      id: "rec-1", status: RecordingStatus.PROCESSED,
      transcript: { notes: "Old generated notes", notes_stale_documents: stale.documents,
        notes_stale_background: stale.background },
    }) as Recording;
    const panel = (stale: { documents?: boolean; background?: boolean }) => (
      <NotesSection active recording={recording(stale)} inFlight={false} isGenerating={false}
        canUndo={false} canRedo={false} onNotesChange={vi.fn()} onGenerateNotes={onGenerateNotes}
        onFindAndReplace={vi.fn()} onUndo={vi.fn()} onRedo={vi.fn()} onExport={vi.fn()} />
    );
    const view = render(panel({}));
    expect(screen.queryByRole("button", { name: "Regenerate" })).not.toBeInTheDocument();

    view.rerender(panel({ background: true }));
    expect(screen.getByText(/moved to or back from the background/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByRole("button", { name: "Regenerate" })).not.toBeInTheDocument();

    // A document arriving as well is a new reason, so the banner comes back.
    view.rerender(panel({ background: true, documents: true }));
    expect(screen.getByText(/Documents and background speakers or lines changed/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Regenerate" }));
    expect(onGenerateNotes).toHaveBeenCalledTimes(1);
  });
});
