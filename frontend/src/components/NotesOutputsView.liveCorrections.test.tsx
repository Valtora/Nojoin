import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AxiosError, type AxiosAdapter, type InternalAxiosRequestConfig } from "axios";
import api from "@/lib/api/client";
import { ClientStatus, RecordingStatus, type NotesOutput, type Recording } from "@/types";
import { useLiveSpeakerNaming } from "./transcript/_hooks/useLiveSpeakerNaming";
import NotesSection from "@/app/(dashboard)/recordings/[id]/_components/NotesSection";

const originalAdapter = api.defaults.adapter;
const saved: NotesOutput = {
  id: 11, recording_id: 1, kind: "notes", name: "Tasks", notes: "Alice will ship",
  notes_revision: "before-name", notes_template_id: null, notes_template_sections: null,
  notes_status: "completed", notes_run_id: null, notes_progress: null, error_message: null,
  notes_coverage: { event_watermark: 3, generated_through_ms: 60_000 },
  created_at: "2026-12-02", updated_at: "2026-12-02",
};
let sets: NotesOutput[];
let refuseName: boolean;
const reads: string[] = [];
const exports: Record<string, unknown>[] = [];
const response = (config: InternalAxiosRequestConfig, data: unknown) => ({
  config, data, status: 200, statusText: "OK", headers: {},
});
const adapter: AxiosAdapter = async (config) => {
  const url = config.url ?? "";
  if (url.endsWith("/notes/outputs")) {
    reads.push(url);
    return response(config, structuredClone(sets));
  }
  if (url.includes("/live/")) {
    if (refuseName) throw new AxiosError("Refused", "ERR_BAD_REQUEST", config, null, {
      ...response(config, { detail: "Naming refused" }), status: 422,
    });
    if (url.includes("/rec-1/")) sets = [{ ...saved, notes: "Ana will ship", notes_revision: "after-name" }];
    return response(config, { live_speaker_names: { LIVE_1: "Ana" }, live_speaker_merges: { LIVE_2: "LIVE_1" } });
  }
  if (url.endsWith("/export")) {
    exports.push(config.params);
    return response(config, new Blob(["Ana will ship"]));
  }
  if (url.endsWith("/notes")) return response(config, { notes_template_id: null });
  if (url.endsWith("/settings")) return response(config, { spellcheck_language: "disabled" });
  return response(config, {});
};

const current = {
  id: "rec-1", access: "owner", status: RecordingStatus.UPLOADING, client_status: ClientStatus.RECORDING,
  transcript: { notes: "", notes_status: "pending", transcript_status: "processing",
    segments: [{ start: 0, end: 1, text: "Speech", speaker: "LIVE_1" }] },
} as Recording;
const handlers = {
  onNotesChange: vi.fn(), onGenerateNotes: vi.fn(), onFindAndReplace: vi.fn(),
  onUndo: vi.fn(), onRedo: vi.fn(), onExport: vi.fn(),
};
const ignoreNames = () => {};
function Naming({ recordingId, merge }: { recordingId: string; merge: boolean }) {
  const naming = useLiveSpeakerNaming(recordingId, ignoreNames);
  return <button onClick={() => void (merge ? naming.mergeLiveSpeaker("LIVE_2", "LIVE_1")
    : naming.renameLiveSpeaker("LIVE_1", "Ana"))}>Correct {recordingId}</button>;
}
const section = (recording = current, inFlight = true) => <NotesSection active recording={recording}
  inFlight={inFlight} canExport={false} isGenerating={false} canUndo={false} canRedo={false} {...handlers} />;

beforeEach(() => {
  Element.prototype.scrollIntoView = vi.fn();
  api.defaults.adapter = adapter;
  sets = [{ ...saved }];
  refuseName = false;
  reads.length = 0;
  exports.length = 0;
});
afterEach(() => {
  api.defaults.adapter = originalAdapter;
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("saved sets after live speaker corrections", () => {
  it.each([false, true])("refreshes after a successful live correction (merge=%s), with no idle polling", async (merge) => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    render(<>{section()}<Naming recordingId="rec-1" merge={merge} /><Naming recordingId="other" merge={merge} /></>);
    fireEvent.click(await screen.findByRole("tab", { name: "Tasks" }));
    await screen.findByText("Alice will ship");
    vi.useFakeTimers();
    const initialReads = reads.length;
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Correct other" })); });
    expect(reads).toHaveLength(initialReads);
    refuseName = true;
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Correct rec-1" })); });
    expect(reads).toHaveLength(initialReads);
    expect(screen.getByText("Alice will ship")).toBeInTheDocument();
    refuseName = false;
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Correct rec-1" })); });
    expect(screen.getByText("Ana will ship")).toBeInTheDocument();
    expect(reads).toHaveLength(initialReads + 1);
    expect(screen.getByText(/Covers the first 1 min\./)).toBeInTheDocument();
    await act(async () => { await vi.advanceTimersByTimeAsync(9000); });
    expect(reads).toHaveLength(initialReads + 1);
  });

  it("exports a set's saved content during capture and regeneration, keeping empty sets and main notes disabled", async () => {
    vi.stubGlobal("URL", class extends URL {
      static createObjectURL = vi.fn(() => "blob:notes");
      static revokeObjectURL = vi.fn();
    });
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    sets = [{ ...saved, notes_status: "generating", notes_run_id: "new-run" }];
    const view = render(section());
    fireEvent.click(await screen.findByRole("tab", { name: "Tasks" }));
    expect(screen.getByTitle("Export Notes")).toBeEnabled();
    fireEvent.click(screen.getByTitle("Export Notes"));
    await waitFor(() => expect(exports).toHaveLength(1));
    expect(exports[0]).toMatchObject({ sections: ["notes"], export_format: "txt", notes_output_id: 11 });
    sets = [{ ...saved, notes: null, notes_status: "generating", notes_run_id: "empty-run" }];
    await act(async () => { window.dispatchEvent(new Event("focus")); });
    expect(screen.getByTitle("Export Notes")).toBeDisabled();
    view.rerender(section({ ...current, status: RecordingStatus.PROCESSED, client_status: undefined,
      transcript: { ...current.transcript!, notes: "Main notes", transcript_status: "completed" } }, false));
    fireEvent.click(screen.getByRole("tab", { name: "Meeting notes" }));
    expect(await screen.findByText("Main notes")).toBeInTheDocument();
    expect(screen.getByTitle("Export Notes")).toBeDisabled();
    expect(exports).toHaveLength(1);
  });
});
