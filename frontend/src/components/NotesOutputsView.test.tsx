import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AxiosError, type AxiosAdapter, type AxiosResponse, type InternalAxiosRequestConfig } from "axios";
import api, { notesConflictOf, updateNotes } from "@/lib/api";
import type { NotesOutput } from "@/types";
import NotesView, { type NotesViewProps } from "./NotesView";
import NotesOutputsView from "./NotesOutputsView";
import type { NotesConflictChoice, NotesSaveOutcome } from "@/lib/notesSave";
import { renderCounter } from "@/test/renderCounts";

const extra: NotesOutput = {
  id: 11, recording_id: 1, kind: "notes", name: "Task list", notes: "Extra tasks",
  notes_revision: "set-revision", notes_template_id: 7, notes_template_sections: "## Tasks",
  notes_status: "completed", notes_run_id: null, notes_progress: null, error_message: null,
  created_at: "2026-10-29", updated_at: "2026-10-29",
};
const props = (): NotesViewProps => ({
  recordingId: "rec-1", notes: "First notes", notesRevision: "main-revision", onNotesChange: vi.fn(),
  onGenerateNotes: vi.fn().mockResolvedValue(undefined), onFindAndReplace: vi.fn().mockResolvedValue(undefined),
  onCancelNotes: vi.fn().mockResolvedValue(undefined), notesRunId: "main-run",
  onUndo: vi.fn(), onRedo: vi.fn(), canUndo: false, canRedo: false, isGenerating: false, onExport: vi.fn(),
});

let sets: NotesOutput[];
let primaryTemplateId: number | null;
let templates: { id: number; name: string; description: string | null }[];
let generateError: string | null;
let listRead: (() => Promise<NotesOutput[]>) | null;
let firstSaveGate: Promise<void> | null;
let saveError: boolean;
let mainNotes: { notes: string; notes_revision: string };
const requests: { method: string; url: string; data: Record<string, unknown> }[] = [];
const originalAdapter = api.defaults.adapter;
const response = (config: InternalAxiosRequestConfig, data: unknown, status = 200): AxiosResponse => ({
  data, status, statusText: "OK", headers: {}, config,
});
const refuse = (config: InternalAxiosRequestConfig, detail: unknown) => {
  throw new AxiosError("Conflict", "ERR_BAD_REQUEST", config, null, response(config, { detail }, 409));
};
const adapter: AxiosAdapter = async (config) => {
  const url = config.url ?? "";
  const method = config.method ?? "get";
  const data = config.data ? JSON.parse(config.data) as Record<string, unknown> : {};
  requests.push({ method, url, data });
  if (url.endsWith("/notes/outputs") && method === "get") return response(config, listRead ? await listRead() : structuredClone(sets));
  if (url.endsWith("/notes/generate")) {
    if (generateError) return refuse(config, generateError);
    const existing = sets.find((item) => item.id === data.output_id);
    const output = { ...(existing ?? extra), ...(data.kind === "glossary" ? {
      kind: "glossary", name: "Glossary", notes_template_id: null, notes_template_sections: null,
    } : {}), notes: existing?.notes ?? null, notes_status: "generating",
      notes_run_id: "set-run", notes_progress: "Drafting this set" };
    sets = [...sets.filter((item) => item.id !== output.id), output];
    return response(config, { output });
  }
  const outputPath = url.match(/\/notes\/outputs\/(\d+)(\/cancel)?$/);
  if (outputPath) {
    const id = Number(outputPath[1]);
    const output = sets.find((item) => item.id === id)!;
    if (outputPath[2]) {
      const cancelled = { ...output, notes_status: "completed", notes_run_id: null, notes_progress: null };
      sets = sets.map((item) => item.id === id ? cancelled : item);
      return response(config, cancelled);
    }
    if (method === "delete") { sets = sets.filter((item) => item.id !== id); return response(config, null, 204); }
    if (firstSaveGate) {
      const gate = firstSaveGate;
      firstSaveGate = null;
      await gate;
    }
    if (saveError) throw new AxiosError("Network unavailable", "ERR_NETWORK", config);
    if (data.base_revision !== output.notes_revision) return refuse(config, {
      code: "notes_conflict", notes: output.notes, notes_revision: output.notes_revision,
    });
    const saved = { ...output, notes: String(data.notes), notes_revision: "saved-revision" };
    sets = sets.map((item) => item.id === id ? saved : item);
    return response(config, saved);
  }
  if (url.endsWith("/notes")) {
    if (method === "put") {
      if (data.base_revision !== mainNotes.notes_revision) return refuse(config, { code: "notes_conflict", ...mainNotes });
      mainNotes = { notes: String(data.notes), notes_revision: "saved-main-revision" };
    }
    return response(config, { ...mainNotes, notes_template_id: primaryTemplateId });
  }
  if (url.includes("notes-templates")) return response(config, { templates, builtin: { name: "Nojoin default", description: null } });
  if (url.endsWith("/settings")) return response(config, { spellcheck_language: "disabled" });
  return response(config, {});
};

beforeEach(() => {
  Element.prototype.scrollIntoView = vi.fn();
  api.defaults.adapter = adapter;
  sets = [];
  templates = [{ id: 7, name: "Task list", description: null }];
  primaryTemplateId = null;
  generateError = null;
  listRead = null;
  firstSaveGate = null;
  saveError = false;
  mainNotes = { notes: "First notes", notes_revision: "main-revision" };
  requests.length = 0;
});
afterEach(async () => {
  cleanup();
  // Tiptap defers editor destruction by 1 ms; let plugins clean up before discarding the fake clock.
  if (vi.isFakeTimers()) await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  api.defaults.adapter = originalAdapter;
  vi.useRealTimers();
});

const chooseExtra = async () => fireEvent.click(await screen.findByRole("tab", { name: "Task list" }));
const setWrites = () => requests.filter((request) => request.url.includes("/notes/outputs/") && request.method === "put");
async function editNotes(text: string) {
  const editor = document.querySelector<HTMLElement>('[contenteditable="true"]')!;
  expect(editor).not.toBeNull();
  await act(async () => { editor.innerHTML = `<p>${text}</p>`; fireEvent.input(editor); });
}

describe("notes sets through the API", () => {
  it("creates glossary suggestions through generation and polling, then appends, regenerates and cancels its run", async () => {
    vi.useFakeTimers();
    const primary = props();
    render(<NotesOutputsView {...primary} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    fireEvent.click(screen.getByRole("button", { name: "Add notes set" }));
    fireEvent.click(screen.getByRole("button", { name: /Glossary suggestions/ }));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(requests.find((request) => request.url.endsWith("/generate"))?.data)
      .toEqual({ notes_template_id: null, create_output: true, kind: "glossary" });
    expect(screen.getByRole("tab", { name: "Glossary", selected: true })).toBeInTheDocument();
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    const finish = async (notes: string) => {
      sets = sets.map((set) => ({ ...set, notes, notes_status: "completed", notes_run_id: null, notes_progress: null }));
      await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
    };
    await finish("ARR: annual recurring revenue");
    expect(screen.getByRole("checkbox", { name: "ARR: annual recurring revenue" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Find more terms" }));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(requests.filter((request) => request.url.endsWith("/generate")).at(-1)?.data)
      .toEqual({ notes_template_id: null, output_id: 11, extract_more: true });
    await finish("ARR: annual recurring revenue\nKafka: event streaming");
    expect(screen.getAllByRole("checkbox")).toHaveLength(2);
    fireEvent.click(screen.getByRole("button", { name: "Replace suggestions" }));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(requests.filter((request) => request.url.endsWith("/generate")).at(-1)?.data)
      .toEqual({ notes_template_id: null, output_id: 11 });
    await finish("SLA: replacement suggestion");
    expect(screen.getByRole("checkbox", { name: "SLA: replacement suggestion" })).toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: "ARR: annual recurring revenue" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Replace suggestions" }));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(requests.find((request) => request.url.endsWith("/outputs/11/cancel"))?.data)
      .toEqual({ notes_run_id: "set-run" });
    expect(primary.onCancelNotes).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Add notes set" }));
    expect(screen.getByRole("button", { name: /Glossary suggestions Already in this meeting/ })).toBeDisabled();
    const outputReads = () => requests.filter((request) => request.url.endsWith("/notes/outputs") && request.method === "get").length;
    const reads = outputReads();
    await act(async () => { await vi.advanceTimersByTimeAsync(9000); });
    expect(outputReads()).toBe(reads);
  });

  it("discovers an automatic glossary when primary generation finishes and gives view-only access", async () => {
    const primary = props();
    const { rerender } = render(<NotesOutputsView {...primary} isGenerating readOnly canGenerate={false} />);
    await waitFor(() => expect(requests.some((request) => request.url.endsWith("/notes/outputs"))).toBe(true));
    sets = [{ ...extra, kind: "glossary", name: "Glossary", notes: "ARR: annual recurring revenue" }];
    rerender(<NotesOutputsView {...primary} isGenerating={false} readOnly canGenerate={false} />);
    fireEvent.click(await screen.findByRole("tab", { name: "Glossary" }));
    expect(await screen.findByText("ARR: annual recurring revenue")).toBeInTheDocument();
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Find more terms" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Replace suggestions" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Add notes set" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Delete set" })).not.toBeInTheDocument();
  });

  it("creates, regenerates and deletes a set while keeping the main notes", async () => {
    render(<NotesOutputsView {...props()} />);
    fireEvent.click(screen.getByRole("button", { name: "Add notes set" }));
    fireEvent.click(await screen.findByRole("button", { name: "Task list" }));
    await screen.findByRole("tab", { name: "Task list", selected: true });
    expect(requests.find((request) => request.url.endsWith("/generate"))?.data).toEqual({ notes_template_id: 7, create_output: true });
    expect(screen.getByRole("button", { name: "Drafting this set" })).toHaveAttribute("aria-disabled", "true");
    sets = [{ ...extra }];
    await act(async () => { window.dispatchEvent(new Event("focus")); });
    await screen.findByText("Extra tasks");
    fireEvent.click(screen.getByRole("button", { name: "Regenerate Notes" }));
    await waitFor(() => expect(requests.filter((request) => request.url.endsWith("/generate"))).toHaveLength(2));
    expect(requests.filter((request) => request.url.endsWith("/generate"))[1].data).toEqual({ notes_template_id: null, output_id: 11 });
    fireEvent.click(await screen.findByRole("button", { name: "Cancel generating notes" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Delete set" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Delete set" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(sets).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Delete set" }));
    fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Delete set" }));
    await screen.findByText("First notes");
    expect(sets).toHaveLength(0);
    expect(screen.queryByRole("tablist")).not.toBeInTheDocument();
  });

  it("saves only the selected set using its own revision and flushes on tab switch", async () => {
    sets = [{ ...extra }];
    const primary = props();
    render(<NotesOutputsView {...primary} />);
    await chooseExtra();
    await screen.findByText("Extra tasks");
    await editNotes("Edited extra");
    fireEvent.click(screen.getByRole("tab", { name: "Meeting notes" }));
    await waitFor(() => expect(setWrites()).toHaveLength(1));
    expect(setWrites()[0].data).toEqual({ notes: "Edited extra", base_revision: "set-revision" });
    expect(primary.onNotesChange).not.toHaveBeenCalled();
    expect(screen.getByText("First notes")).toBeInTheDocument();
    fireEvent.click(screen.getByTitle("Export Notes"));
    expect(primary.onExport).toHaveBeenCalledOnce();
  });

  it("shows generation errors without losing the original notes", async () => {
    generateError = "This recording is being reprocessed. Try again once processing has finished.";
    render(<NotesOutputsView {...props()} />);
    fireEvent.click(screen.getByRole("button", { name: "Add notes set" }));
    fireEvent.click(await screen.findByRole("button", { name: "Task list" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(generateError);
    expect(screen.getByText("First notes")).toBeInTheDocument();
  });

  it("offers only templates not already on the meeting", async () => {
    sets = [{ ...extra }];
    primaryTemplateId = 8;
    templates = [7, 8, 9].map((id) => ({ id, name: { 7: "Task list", 8: "Minutes", 9: "Brief" }[id]!, description: null }));
    render(<NotesOutputsView {...props()} />);
    await screen.findByRole("tab", { name: "Task list" });
    fireEvent.click(screen.getByRole("button", { name: "Add notes set" }));
    expect(await screen.findByRole("button", { name: "Task listAlready in this meeting" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "MinutesAlready in this meeting" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: /Nojoin default/ })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Brief" })).toBeEnabled();
  });

  it("keeps set progress and Cancel separate from the main run and supports keyboard tabs", async () => {
    sets = [{ ...extra, notes_status: "generating", notes_run_id: "set-run", notes_progress: "Set progress" }];
    const primary = { ...props(), isGenerating: true, generatingStep: "Main progress" };
    render(<NotesOutputsView {...primary} />);
    const mainTab = await screen.findByRole("tab", { name: "Meeting notes" });
    expect(screen.getByRole("button", { name: "Main progress" })).toBeInTheDocument();
    fireEvent.keyDown(mainTab, { key: "ArrowRight" });
    expect(screen.getByRole("tab", { name: "Task list", selected: true })).toHaveFocus();
    expect(screen.queryByRole("button", { name: "Main progress" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Set progress" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Cancel generating notes" }));
    await waitFor(() => expect(requests.some((request) => request.url.endsWith("/outputs/11/cancel"))).toBe(true));
    expect(requests.find((request) => request.url.endsWith("/outputs/11/cancel"))?.data).toEqual({ notes_run_id: "set-run" });
    expect(primary.onCancelNotes).not.toHaveBeenCalled();
    await screen.findByRole("button", { name: "Regenerate Notes" });
    fireEvent.keyDown(screen.getByRole("tab", { name: "Task list" }), { key: "Home" });
    expect(screen.getByRole("button", { name: "Main progress" })).toBeInTheDocument();
  });

  it("lets view-only readers open sets with safe links and shows no write controls", async () => {
    sets = [{ ...extra, notes: '[Read this](https://example.com)' }];
    render(<NotesOutputsView {...props()} readOnly canGenerate={false} />);
    await chooseExtra();
    const link = await screen.findByRole("link", { name: "Read this" });
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    expect(link.closest("[contenteditable]")).toHaveAttribute("contenteditable", "false");
    for (const name of ["Add notes set", "Delete set", "Regenerate Notes", "Cancel generating notes"]) {
      expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
    }
    for (const title of ["Bold", "Undo", "Redo", "Find & Replace"]) expect(screen.queryByTitle(title)).not.toBeInTheDocument();
    expect(requests.filter((request) => request.method !== "get")).toHaveLength(0);
  });

  it("refuses an edit made before another save and lets the reader choose the saved version", async () => {
    sets = [{ ...extra }];
    render(<NotesOutputsView {...props()} />);
    await chooseExtra();
    await screen.findByText("Extra tasks");
    await editNotes("My edit");
    sets = [{ ...extra, notes: "Other person's edit", notes_revision: "other-revision" }];
    const alert = await screen.findByRole("alert", {}, { timeout: 2500 });
    expect(alert).toHaveTextContent("changed in another tab");
    expect(screen.getByText("My edit")).toBeInTheDocument();
    expect(setWrites()[0].data.base_revision).toBe("set-revision");
    fireEvent.click(screen.getByRole("button", { name: "Use saved version" }));
    await screen.findByText("Other person's edit");
    expect(sets[0].notes).toBe("Other person's edit");
  });

  it("discards a set's pending debounce when choosing the saved version", async () => {
    sets = [{ ...extra }];
    render(<NotesOutputsView {...props()} />);
    await chooseExtra();
    await screen.findByText("Extra tasks");
    vi.useFakeTimers();
    await editNotes("Refused edit");
    sets = [{ ...extra, notes: "Other person's edit", notes_revision: "other-revision" }];
    await act(async () => { await vi.advanceTimersByTimeAsync(1100); });
    expect(screen.getByRole("alert")).toHaveTextContent("changed in another tab");
    await editNotes("Pending rejected draft");
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Use saved version" })); });
    expect(screen.getByText("Other person's edit")).toBeInTheDocument();
    await act(async () => { await vi.advanceTimersByTimeAsync(1100); });
    expect(setWrites()).toHaveLength(1);
    await act(async () => { fireEvent.click(screen.getByRole("tab", { name: "Meeting notes" })); });
    expect(setWrites()).toHaveLength(1);
    expect(sets[0].notes).toBe("Other person's edit");
  });

  it("discards the main notes' pending debounce when adopting the saved version", async () => {
    let choose!: (choice: NotesConflictChoice) => void;
    const save: NotesViewProps["onNotesChange"] = async (notes, revision): Promise<NotesSaveOutcome> => {
      try {
        const saved = await updateNotes("rec-1", notes, revision());
        return { status: "saved", revision: saved.notes_revision };
      } catch (cause) {
        if (!notesConflictOf(cause)) throw cause;
        return { status: "conflict", resolution: new Promise((resolve) => { choose = resolve; }) };
      }
    };
    const primary = { ...props(), onNotesChange: save };
    const view = render(<NotesView {...primary} />);
    await screen.findByText("First notes");
    vi.useFakeTimers();
    await editNotes("Refused main edit");
    mainNotes = { notes: "Other person's main edit", notes_revision: "other-main-revision" };
    await act(async () => { await vi.advanceTimersByTimeAsync(1100); });
    view.rerender(<NotesView {...primary} notes={mainNotes.notes} notesRevision={mainNotes.notes_revision} />);
    await editNotes("Pending rejected main draft");
    await act(async () => choose({ choice: "theirs" }));
    expect(screen.getByText("Other person's main edit")).toBeInTheDocument();
    await act(async () => { await vi.advanceTimersByTimeAsync(1100); });
    const mainWrites = () => requests.filter((request) => request.method === "put" && request.url.endsWith("/notes"));
    expect(mainWrites()).toHaveLength(1);
    await editNotes("Fresh main edit");
    await act(async () => { await vi.advanceTimersByTimeAsync(1100); });
    expect(mainWrites()[1].data.base_revision).toBe("other-main-revision");
    expect(mainNotes.notes).toBe("Fresh main edit");
    view.unmount();
    expect(mainWrites()).toHaveLength(2);
  });

  it("polls a generating background set, stops when completed and refreshes idle sets on focus", async () => {
    sets = [{ ...extra, notes_status: "generating", notes_run_id: "set-run" }];
    vi.useFakeTimers();
    render(<NotesOutputsView {...props()} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(screen.getByRole("tab", { name: "Meeting notes", selected: true })).toBeInTheDocument();
    const reads = () => requests.filter((request) => request.url.endsWith("/notes/outputs") && request.method === "get");
    expect(reads()).toHaveLength(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
    expect(reads()).toHaveLength(2);
    sets = [{ ...extra }];
    await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
    expect(reads()).toHaveLength(3);
    await act(async () => { await vi.advanceTimersByTimeAsync(9000); });
    expect(reads()).toHaveLength(3);
    sets = [{ ...extra, notes: "Changed while idle" }];
    await act(async () => { window.dispatchEvent(new Event("focus")); });
    expect(reads()).toHaveLength(4);
    await act(async () => { fireEvent.click(screen.getByRole("tab", { name: "Task list" })); });
    expect(screen.getByText("Changed while idle")).toBeInTheDocument();
  });

  it("does not redraw the notes wrapper or view for an unchanged focus response", async () => {
    sets = [{ ...extra }];
    render(<NotesOutputsView {...props()} />);
    await chooseExtra();
    await screen.findByText("Extra tasks");
    // Tiptap reports its editor on the next tick; finish mounting before measuring.
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
    const counter = await renderCounter();
    try {
      await counter.take();
      await act(async () => { window.dispatchEvent(new Event("focus")); });
      const unchanged = await counter.take();
      expect(unchanged("components/NotesOutputsView.tsx", "NotesOutputsView")).toBe(0);
      expect(unchanged("components/NotesView.tsx", "NotesView")).toBe(0);
      sets = [{ ...extra, notes: "Changed after focus", notes_revision: "focus-revision" }];
      await act(async () => { window.dispatchEvent(new Event("focus")); });
      expect(screen.getByText("Changed after focus")).toBeInTheDocument();
    } finally { await counter.stop(); }
  });

  it("does not adopt a poll fetched before a newer save", async () => {
    sets = [{ ...extra }];
    render(<NotesOutputsView {...props()} />);
    await chooseExtra();
    await screen.findByText("Extra tasks");
    let finishRead!: (outputs: NotesOutput[]) => void;
    listRead = () => new Promise((resolve) => { finishRead = resolve; });
    await act(async () => { window.dispatchEvent(new Event("focus")); });
    await editNotes("Newer edit");
    await waitFor(() => expect(setWrites()).toHaveLength(1), { timeout: 2500 });
    await act(async () => finishRead([{ ...extra }]));
    expect(screen.getByText("Newer edit")).toBeInTheDocument();
    await editNotes("Next edit");
    fireEvent.click(screen.getByRole("tab", { name: "Meeting notes" }));
    await waitFor(() => expect(setWrites()).toHaveLength(2));
    expect(setWrites()[1].data.base_revision).toBe("saved-revision");
  });

  it("queues a second debounce behind this tab's slow save without an own conflict", async () => {
    sets = [{ ...extra }];
    let finishFirstSave!: () => void;
    firstSaveGate = new Promise<void>((resolve) => { finishFirstSave = resolve; });
    render(<NotesOutputsView {...props()} />);
    await chooseExtra();
    await screen.findByText("Extra tasks");
    await editNotes("First edit");
    await waitFor(() => expect(setWrites()).toHaveLength(1), { timeout: 2500 });
    await editNotes("Latest edit");
    // Let the second debounce expire while the first network request is held.
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 1150)); });
    expect(setWrites()).toHaveLength(1);
    await act(async () => finishFirstSave());
    await waitFor(() => expect(setWrites()).toHaveLength(2));
    expect(setWrites().map((request) => request.data.base_revision)).toEqual(["set-revision", "saved-revision"]);
    await waitFor(() => expect(sets[0].notes).toBe("Latest edit"));
    expect(screen.getByText("Latest edit")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("keeps the edited set mounted if saving before a tab switch fails", async () => {
    sets = [{ ...extra }];
    render(<NotesOutputsView {...props()} />);
    await chooseExtra();
    await screen.findByText("Extra tasks");
    await editNotes("Unsaved draft");
    saveError = true;
    fireEvent.click(screen.getByRole("tab", { name: "Meeting notes" }));
    await screen.findByRole("alert");
    expect(screen.getByRole("tab", { name: "Task list", selected: true })).toBeInTheDocument();
    expect(screen.getByText("Unsaved draft")).toBeInTheDocument();
    expect(sets[0].notes).toBe("Extra tasks");
    saveError = false;
    await editNotes("Recovered draft");
    fireEvent.click(screen.getByRole("tab", { name: "Meeting notes" }));
    await waitFor(() => expect(screen.getByRole("tab", { name: "Meeting notes", selected: true })).toBeInTheDocument());
    expect(sets[0].notes).toBe("Recovered draft");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("saves a pending edit before immediate regeneration and shows the generated result", async () => {
    sets = [{ ...extra }];
    render(<NotesOutputsView {...props()} />);
    await chooseExtra();
    await screen.findByText("Extra tasks");
    await editNotes("Edited before regenerate");
    fireEvent.click(screen.getByRole("button", { name: "Regenerate Notes" }));
    await waitFor(() => expect(requests.some((request) => request.url.endsWith("/generate"))).toBe(true));
    expect(requests.filter((request) => request.method === "put" || request.url.endsWith("/generate"))
      .map((request) => request.method)).toEqual(["put", "post"]);
    sets = [{ ...extra, notes: "New generated result", notes_revision: "generated-revision" }];
    await act(async () => { window.dispatchEvent(new Event("focus")); });
    await screen.findByText("New generated result");
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 1150)); });
    expect(screen.getByText("New generated result")).toBeInTheDocument();
    expect(setWrites()).toHaveLength(1);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("reloads every set after the meeting-wide replace", async () => {
    sets = [{ ...extra }];
    const primary = props();
    primary.onFindAndReplace = vi.fn(async () => { sets = [{ ...extra, notes: "Extra jobs", notes_revision: "replacement" }]; });
    render(<NotesOutputsView {...primary} />);
    await chooseExtra();
    await screen.findByText("Extra tasks");
    fireEvent.click(screen.getByTitle("Find & Replace"));
    fireEvent.change(screen.getByPlaceholderText("Find..."), { target: { value: "tasks" } });
    fireEvent.change(screen.getByPlaceholderText("Replace..."), { target: { value: "jobs" } });
    fireEvent.click(screen.getByRole("button", { name: "Replace All" }));
    await screen.findByText("Extra jobs");
    expect(primary.onFindAndReplace).toHaveBeenCalledWith("tasks", "jobs", { caseSensitive: false, useRegex: false });
  });
});
