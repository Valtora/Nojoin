import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AxiosAdapter, InternalAxiosRequestConfig } from "axios";
import api from "@/lib/api/client";
import { ClientStatus, RecordingStatus, type NotesOutput, type Recording } from "@/types";
import { renderCounter } from "@/test/renderCounts";
import NotesSection from "./NotesSection";

const initialSet: NotesOutput = {
  id: 11, recording_id: 1, kind: "notes", name: "Task list", notes: "Earlier snapshot",
  notes_revision: "set-revision", notes_template_id: 7, notes_template_sections: "## Tasks",
  notes_status: "completed", notes_run_id: null, notes_progress: null, error_message: null,
  notes_coverage: { event_watermark: 3, generated_through_ms: 34 * 60_000 },
  created_at: "2026-12-02", updated_at: "2026-12-02",
};
let sets: NotesOutput[];
let dispatchFailed: boolean;
const requests: { url: string; method: string; data: Record<string, unknown> }[] = [];
const originalAdapter = api.defaults.adapter;
const response = (config: InternalAxiosRequestConfig, data: unknown) => ({
  config, data, status: 200, statusText: "OK", headers: {},
});
const adapter: AxiosAdapter = async (config) => {
  const url = config.url ?? "";
  const method = config.method ?? "get";
  const data = config.data ? JSON.parse(config.data) as Record<string, unknown> : {};
  requests.push({ url, method, data });
  if (url.endsWith("/notes/outputs")) return response(config, structuredClone(sets));
  if (url.endsWith("/notes/generate")) {
    const old = sets.find((set) => set.id === data.output_id);
    const source = old ?? (data.notes_template_id === 8 ? {
      ...initialSet, id: 12, name: "Decisions", notes_template_id: 8,
    } : initialSet);
    const output = { ...source, notes: old?.notes ?? null,
      notes_coverage: old?.notes_coverage ?? null, notes_status: dispatchFailed ? "error" : "generating",
      notes_run_id: dispatchFailed ? null : "live-set-run", notes_progress: dispatchFailed ? null : "Drafting this set",
      error_message: dispatchFailed ? "Could not start this notes set. Please try again." : null };
    sets = [...sets.filter((set) => set.id !== output.id), output];
    return response(config, { output });
  }
  if (url.endsWith("/outputs/11/cancel")) {
    sets = sets.map((set) => ({ ...set, notes_status: set.notes ? "completed" : "pending",
      notes_run_id: null, notes_progress: null }));
    return response(config, sets[0]);
  }
  if (url.includes("notes-templates")) return response(config, {
    templates: [{ id: 7, name: "Task list", description: null }, { id: 8, name: "Decisions", description: null }],
    builtin: { name: "Nojoin default", description: null },
  });
  if (url.endsWith("/settings")) return response(config, { spellcheck_language: "disabled" });
  return response(config, {});
};

beforeEach(() => {
  Element.prototype.scrollIntoView = vi.fn();
  api.defaults.adapter = adapter;
  sets = [];
  dispatchFailed = false;
  requests.length = 0;
});
afterEach(() => { api.defaults.adapter = originalAdapter; });

const recording = (lineCount = 1) => ({
  id: "rec-1", status: RecordingStatus.UPLOADING, client_status: ClientStatus.RECORDING,
  access: "owner", transcript: { notes: "", notes_status: "pending", transcript_status: "processing",
    segments: Array.from({ length: lineCount }, (_, index) => ({
      start: index, end: index + 1, text: `Speech ${index}`, speaker: "SPEAKER_00",
    })),
  },
} as Recording);
const handlers = () => ({
  onNotesChange: vi.fn(), onGenerateNotes: vi.fn().mockResolvedValue(undefined),
  onCancelNotes: vi.fn().mockResolvedValue(undefined), onFindAndReplace: vi.fn().mockResolvedValue(undefined),
  onUndo: vi.fn(), onRedo: vi.fn(), onExport: vi.fn(),
});
const chooseSet = async () => fireEvent.click(await screen.findByRole("tab", { name: "Task list" }));

describe("extra notes sets during capture", () => {
  it("adds and cancels a set before primary notes while retaining the meeting's capture state", async () => {
    const main = handlers();
    render(<NotesSection active recording={recording()} inFlight isGenerating={false}
      canUndo={false} canRedo={false} {...main} />);
    expect(screen.getByText(/Meeting notes will be available once processing finishes/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Generate Notes" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Add notes set" }));
    fireEvent.click(await screen.findByRole("button", { name: "Task list" }));
    await screen.findByRole("button", { name: "Drafting this set" });
    expect(requests.find((request) => request.url.endsWith("/generate"))?.data)
      .toEqual({ notes_template_id: 7, create_output: true });
    fireEvent.click(screen.getByRole("button", { name: "Cancel generating notes" }));
    await waitFor(() => expect(requests.some((request) => request.url.endsWith("/outputs/11/cancel"))).toBe(true));
    expect(requests.find((request) => request.url.endsWith("/outputs/11/cancel"))?.data)
      .toEqual({ notes_run_id: "live-set-run" });
    fireEvent.click(screen.getByRole("tab", { name: "Meeting notes" }));
    expect(screen.getByText(/Meeting notes will be available once processing finishes/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Generate Notes" })).not.toBeInTheDocument();
    expect(main.onGenerateNotes).not.toHaveBeenCalled();
    expect(main.onCancelNotes).not.toHaveBeenCalled();
  });

  it("keeps saved coverage with previous content through regeneration, cancellation and failure", async () => {
    sets = [{ ...initialSet }];
    render(<NotesSection active recording={recording()} inFlight isGenerating={false}
      canUndo={false} canRedo={false} {...handlers()} />);
    await chooseSet();
    expect(screen.getByText(/Covers the first 34 min\./)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Regenerate Notes" }));
    await screen.findByRole("button", { name: "Drafting this set" });
    expect(screen.getByText("Earlier snapshot")).toBeInTheDocument();
    expect(screen.getByText(/Covers the first 34 min\./)).toBeInTheDocument();
    expect(requests.find((request) => request.url.endsWith("/generate"))?.data)
      .toEqual({ notes_template_id: null, output_id: 11 });
    fireEvent.click(screen.getByRole("button", { name: "Cancel generating notes" }));
    await screen.findByRole("button", { name: "Regenerate Notes" });
    expect(screen.getByText(/Covers the first 34 min\./)).toBeInTheDocument();
    sets = [{ ...initialSet, notes_status: "error", error_message: "Try generating again." }];
    await act(async () => { window.dispatchEvent(new Event("focus")); });
    expect(await screen.findByRole("alert")).toHaveTextContent("Try generating again.");
    expect(screen.getByText("Earlier snapshot")).toBeInTheDocument();
    expect(screen.getByText(/Covers the first 34 min\./)).toBeInTheDocument();
    sets = [{ ...initialSet, notes_coverage: { event_watermark: 4, generated_through_ms: 35 * 60_000 + 12_000 } }];
    await act(async () => { window.dispatchEvent(new Event("focus")); });
    expect(await screen.findByText(/Covers the first 35 min 12 sec\./)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: "Meeting notes" }));
    expect(screen.queryByText(/Covers the first/)).not.toBeInTheDocument();
  });

  it.each(["view", "reprocess"])("keeps %s sets readable with no write controls", async (mode) => {
    sets = [{ ...initialSet }];
    const current = recording();
    if (mode === "view") current.access = "view";
    const view = render(<NotesSection active recording={current} inFlight hasRetainedPublication={mode === "reprocess"}
      isGenerating={false} canUndo={false} canRedo={false} {...handlers()} />);
    await chooseSet();
    expect(await screen.findByText("Earlier snapshot")).toBeInTheDocument();
    expect(screen.getByText(/Covers the first 34 min\./)).toBeInTheDocument();
    for (const name of ["Add notes set", "Regenerate Notes", "Delete set", "Cancel generating notes"]) {
      expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
    }
    expect(document.querySelector('[contenteditable="true"]')).toBeNull();
    expect(requests.filter((request) => request.method !== "get")).toHaveLength(0);
    if (mode === "reprocess") {
      view.rerender(<NotesSection active recording={{ ...current, status: RecordingStatus.PROCESSED,
        client_status: undefined }} hasRetainedPublication isGenerating={false}
        canUndo={false} canRedo={false} {...handlers()} />);
      expect(screen.getByRole("button", { name: "Regenerate Notes" })).toBeInTheDocument();
    }
  });

  it("shows a dispatch error on the new set and retries that set", async () => {
    dispatchFailed = true;
    const main = handlers();
    render(<NotesSection active recording={recording()} inFlight isGenerating={false}
      canUndo={false} canRedo={false} {...main} />);
    fireEvent.click(screen.getByRole("button", { name: "Add notes set" }));
    fireEvent.click(await screen.findByRole("button", { name: "Task list" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not start this notes set. Please try again.");
    expect(screen.getByRole("tab", { name: "Task list", selected: true })).toBeInTheDocument();
    dispatchFailed = false;
    fireEvent.click(screen.getByTitle("Generate Notes with AI"));
    await screen.findByRole("button", { name: "Drafting this set" });
    expect(requests.filter((request) => request.url.endsWith("/generate")).map((request) => request.data))
      .toEqual([{ notes_template_id: 7, create_output: true }, { notes_template_id: null, output_id: 11 }]);
    expect(main.onGenerateNotes).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("tab", { name: "Meeting notes" }));
    expect(screen.getByText(/Meeting notes will be available once processing finishes/)).toBeInTheDocument();
  });

  it("waits for transcript text before offering Add", async () => {
    const view = render(<NotesSection active recording={recording(0)} inFlight isGenerating={false}
      canUndo={false} canRedo={false} {...handlers()} />);
    expect(screen.queryByRole("button", { name: "Add notes set" })).not.toBeInTheDocument();
    view.rerender(<NotesSection active recording={recording(1)} inFlight isGenerating={false}
      canUndo={false} canRedo={false} {...handlers()} />);
    expect(screen.getByRole("button", { name: "Add notes set" })).toBeInTheDocument();
  });

  it("can add another set after capture finishes without primary notes", async () => {
    sets = [{ ...initialSet }];
    const main = handlers();
    const current = { ...recording(), access: "edit" as const };
    const view = render(<NotesSection active recording={current} inFlight isGenerating={false}
      canUndo={false} canRedo={false} {...main} />);
    await chooseSet();
    expect(screen.getByRole("button", { name: "Add notes set" })).toBeInTheDocument();
    view.rerender(<NotesSection active recording={{ ...current, status: RecordingStatus.PROCESSED,
      client_status: undefined, transcript: { ...current.transcript!, transcript_status: "completed",
        notes_status: "error" } }} isGenerating={false} canUndo={false} canRedo={false} {...main} />);
    fireEvent.click(screen.getByRole("button", { name: "Add notes set" }));
    expect(await screen.findByRole("button", { name: "Task listAlready in this meeting" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Decisions" }));
    await screen.findByRole("tab", { name: "Decisions", selected: true });
    expect(requests.find((request) => request.url.endsWith("/generate"))?.data)
      .toEqual({ notes_template_id: 8, create_output: true });
    expect(sets.map((set) => set.id)).toEqual([11, 12]);
    expect(main.onGenerateNotes).not.toHaveBeenCalled();
  });

  it("keeps a selected set running through pause, Stop and the final notes pipeline", async () => {
    sets = [{ ...initialSet, notes_status: "generating", notes_run_id: "live-set-run", notes_progress: "Set progress" }];
    const main = handlers();
    const panel = (status: RecordingStatus, completed = false) => <NotesSection active
      recording={{ ...recording(), status, client_status: undefined,
        transcript: { ...recording().transcript!, transcript_status: completed ? "completed" : "processing",
          notes_status: completed ? "generating" : "pending", notes_run_id: completed ? "final-main-run" : null,
          notes_progress: completed ? "Final meeting notes" : null } }}
      inFlight isGenerating={completed} canUndo={false} canRedo={false} {...main} />;
    const view = render(panel(RecordingStatus.UPLOADING));
    await chooseSet();
    expect(screen.getByRole("button", { name: "Set progress" })).toBeInTheDocument();
    for (const status of [RecordingStatus.PAUSED, RecordingStatus.UPLOADING, RecordingStatus.QUEUED, RecordingStatus.PROCESSING]) {
      view.rerender(panel(status));
      expect(screen.getByRole("tab", { name: "Task list", selected: true })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Set progress" })).toBeInTheDocument();
    }
    view.rerender(panel(RecordingStatus.PROCESSING, true));
    expect(screen.getByRole("button", { name: "Set progress" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Final meeting notes" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: "Meeting notes" }));
    expect(screen.getByRole("button", { name: "Final meeting notes" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Cancel generating notes" }));
    await waitFor(() => expect(main.onCancelNotes).toHaveBeenCalledWith("final-main-run"));
    expect(requests.filter((request) => request.method !== "get")).toHaveLength(0);
    await chooseSet();
    expect(screen.getByRole("button", { name: "Set progress" })).toBeInTheDocument();
    expect(main.onGenerateNotes).not.toHaveBeenCalled();
  });

  it("does not rerender sets or their editor when a 3,000-line transcript grows", async () => {
    sets = Array.from({ length: 10 }, (_, index) => ({ ...initialSet, id: 11 + index,
      name: index === 0 ? "Task list" : `Set ${index}` }));
    const view = render(<NotesSection active recording={recording(3000)} inFlight isGenerating={false}
      canUndo={false} canRedo={false} {...handlers()} />);
    await chooseSet();
    await screen.findByText("Earlier snapshot");
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
    const counter = await renderCounter();
    try {
      await counter.take();
      // The live reader's parent receives a fresh snapshot and fresh event closures.
      view.rerender(<NotesSection active recording={recording(3001)} inFlight isGenerating={false}
        canUndo={false} canRedo={false} {...handlers()} />);
      const live = await counter.take();
      expect(live("components/NotesOutputsView.tsx", "NotesOutputsView")).toBe(0);
      expect(live("components/NotesView.tsx", "NotesView")).toBe(0);
      expect(screen.getByRole("tab", { name: "Task list", selected: true })).toBeInTheDocument();
      expect(screen.getByText(/Covers the first 34 min\./)).toBeInTheDocument();
    } finally { await counter.stop(); }
  });
});
