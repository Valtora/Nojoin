import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { forgetNoteOutboxes } from "@/lib/notes/noteOutboxes";
import { ClientStatus, RecordingStatus, type Recording } from "@/types";
import NotesSection from "../_components/NotesSection";
import { IDLE_RECORDING_POLL_INTERVAL_MS, useRecordingDetail } from "./useRecordingDetail";
import { NOTES_RETRY_MS } from "./useUnsavedNotes";

// The recording page's notes save path end to end, the hook's saves and
// read-backs feeding NotesView, with every request held until a test lets it
// answer (#1077).
const mocks = vi.hoisted(() => ({
  getRecording: vi.fn(), getRecordingIfChanged: vi.fn(), getTranscript: vi.fn(), updateNotes: vi.fn(),
  notify: vi.fn(), router: { push: vi.fn(), refresh: vi.fn() },
  navigation: { activePanel: "notes", chatPanelHeight: 30, setChatPanelHeight: vi.fn(), setActivePanel: vi.fn() },
}));

vi.mock("next/navigation", () => ({ useRouter: () => mocks.router }));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/api")>(),
  getRecording: (...args: unknown[]) => mocks.getRecording(...args),
  getRecordingIfChanged: (...args: unknown[]) => mocks.getRecordingIfChanged(...args),
  getTranscriptUtterances: (...args: unknown[]) => mocks.getTranscript(...args),
  updateNotes: (...args: unknown[]) => mocks.updateNotes(...args),
  getGlobalSpeakers: async () => [], getSettings: async () => ({}), listNotesTemplates: async () => [],
}));
vi.mock("@/lib/api/transcript", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/api/transcript")>(),
  getTranscriptUtterances: (...args: unknown[]) => mocks.getTranscript(...args),
}));
vi.mock("@/lib/notificationStore", () => ({
  useNotificationStore: () => ({ addNotification: mocks.notify, dismissToast: vi.fn() }),
}));
vi.mock("@/lib/store", () => ({ useNavigationStore: () => mocks.navigation }));
vi.mock("@/lib/notes/useNoteOutbox", () => ({ useRecordingNotes: () => [] }));
vi.mock("@/lib/notes/useNoteEdits", () => ({ useNoteEdits: () => ({}) }));
vi.mock("@/components/recordings/_hooks/useRecordingActions", () => ({ useRecordingActions: () => ({}) }));
vi.mock("@/components/ViewportDensityProvider", () => ({
  useViewportDensity: () => ({ isCompact: false, isMobile: false }),
}));

// The editor is stubbed: a test reports typing as an editor update and reads
// the document NotesView last gave it.
let typeInEditor: (content: string) => void = () => {};
let editorContent: string | null = null;
vi.mock("@/components/RichTextEditor", () => ({
  default: ({ content, onChange }: { content: string; onChange: (content: string) => void }) => {
    typeInEditor = onChange;
    editorContent = content;
    return null;
  },
}));

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

const withNotes = (notes: string, revision: string, changeSequence: number): Recording => ({
  id: "rec-1", created_at: "2026-11-01T10:00:00Z", updated_at: "2026-11-01T10:00:00Z",
  name: "Weekly sync", meeting_uid: "meeting-1", status: RecordingStatus.PROCESSED,
  client_status: ClientStatus.IDLE, has_audio: true, has_proxy: true, speakers: [],
  upload_progress: 100, processing_progress: 100, is_archived: false, is_deleted: false,
  transcript: {
    id: 1, created_at: "2026-11-01", updated_at: "2026-11-01", recording_id: "rec-1", segments: [],
    change_sequence: changeSequence, notes, notes_revision: revision,
  },
});

const params = Promise.resolve({ id: "rec-1" });

/** The page draws the notes in another place for each layout, so a new layout is a new editor. */
function NotesPage({ layout = "wide" }: { layout?: "wide" | "narrow" }) {
  const page = useRecordingDetail({ params });
  if (!page.recording) return null;
  return <NotesSection
    key={layout}
    active
    recording={page.recording}
    inFlight={page.recording.status === RecordingStatus.PROCESSING}
    unsavedNotes={page.unsavedNotes}
    onNotesChange={page.handleNotesChange}
    onGenerateNotes={vi.fn()}
    onFindAndReplace={vi.fn()}
    onUndo={page.handleNotesUndo}
    onRedo={vi.fn()}
    canUndo={page.canUndoNotes}
    canRedo={false}
    isGenerating={false}
    onExport={vi.fn()}
  />;
}

const advance = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });

const ONE = "Alice Example will send the plan.";
const TWO = `${ONE}\n\nBob Example books the room.`;
const THREE = `${TWO} On Friday.`;

const refusedWith = (status: number, detail: unknown) => Object.assign(new Error(`status ${status}`), {
  response: { status, data: { detail } },
});
const busy = () => refusedWith(409, { code: "notes_busy", message: "Notes are being generated." });
const conflict = (notes: string, revision: string) =>
  refusedWith(409, { code: "notes_conflict", notes, notes_revision: revision });
const saved = (notes: string, revision: string) => ({ notes, notes_revision: revision, status: "ok" });

describe("typed notes on their way to the server", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.spyOn(console, "error").mockImplementation(() => {});
    mocks.getRecording.mockReset().mockResolvedValue(withNotes(ONE, "rev-a", 0));
    mocks.getRecordingIfChanged.mockReset().mockResolvedValue(null);
    mocks.getTranscript.mockReset().mockResolvedValue({
      recording_id: "rec-1", revision: 1, speakers: [], tombstones: [], utterances: [],
    });
    mocks.updateNotes.mockReset();
    mocks.notify.mockReset();
  });
  afterEach(() => {
    cleanup();
    forgetNoteOutboxes();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("keeps text typed after it when the next save goes out before its read-back lands (#1077)", async () => {
    render(<NotesPage />);
    await advance(0);
    expect(editorContent).toBe(ONE);

    const firstSave = deferred<unknown>();
    const firstReadBack = deferred<Recording>();
    const secondSave = deferred<unknown>();
    const secondReadBack = deferred<Recording>();
    mocks.updateNotes.mockReturnValueOnce(firstSave.promise).mockReturnValueOnce(secondSave.promise);
    mocks.getRecording.mockReturnValueOnce(firstReadBack.promise).mockReturnValueOnce(secondReadBack.promise);

    act(() => typeInEditor(TWO));
    await advance(1000);
    expect(mocks.updateNotes).toHaveBeenLastCalledWith("rec-1", TWO, "rev-a");

    // Typed during the first save's round trip, then a pause: the second save
    // goes out once the debounce passes, before the first read-back lands.
    act(() => typeInEditor(THREE));
    await act(async () => firstSave.resolve({ notes: TWO, notes_revision: "rev-b", status: "ok" }));
    await advance(1000);
    // The first save settles before React draws its read-back, as in a browser,
    // where the render comes in a later task.
    await act(async () => {
      firstReadBack.resolve(withNotes(TWO, "rev-b", 1));
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(editorContent).toBe(THREE);

    await act(async () => secondSave.resolve({ notes: THREE, notes_revision: "rev-c", status: "ok" }));
    await act(async () => secondReadBack.resolve(withNotes(THREE, "rev-c", 2)));

    expect(editorContent).toBe(THREE);
    expect(mocks.updateNotes.mock.calls).toEqual([
      ["rec-1", TWO, "rev-a"],
      ["rec-1", THREE, "rev-b"],
    ]);
    expect(mocks.notify).not.toHaveBeenCalled();
  });

  it("sends the last words typed before leaving, and gives all of the text back once", async () => {
    const page = render(<NotesPage />);
    await advance(0);
    mocks.updateNotes.mockRejectedValue(new Error("offline"));
    act(() => typeInEditor(TWO));
    await advance(1000);
    mocks.notify.mockReset();

    act(() => typeInEditor(THREE));
    page.unmount();
    await advance(60_000);

    expect(mocks.updateNotes.mock.calls).toEqual([
      ["rec-1", TWO, "rev-a"],
      ["rec-1", THREE, "rev-a"],
    ]);
    expect(mocks.notify).toHaveBeenCalledTimes(1);
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    mocks.notify.mock.lastCall![0].actions[0].onClick();
    vi.unstubAllGlobals();
    expect(writeText).toHaveBeenCalledWith(THREE);
  });

  it.each([
    ["waits for a run", () => Promise.reject(busy()), "rev-a"],
    ["is in conflict", () => Promise.reject(conflict("Bob's notes", "rev-bob")), "rev-a"],
    ["is on its way", () => new Promise(() => undefined), null],
  ])("goes on with text that %s when the layout changes", async (_, answer, base) => {
    const page = render(<NotesPage />);
    await advance(0);
    mocks.updateNotes.mockImplementation(answer);
    act(() => typeInEditor(TWO));
    await advance(1000);
    // A poll reads Bob's edit, which does not take its place either.
    mocks.getRecordingIfChanged.mockResolvedValue({ recording: withNotes("Bob's notes", "rev-bob", 1), etag: null });
    await advance(IDLE_RECORDING_POLL_INTERVAL_MS);

    page.rerender(<NotesPage layout="narrow" />);
    expect(editorContent).toBe(TWO);

    act(() => typeInEditor(THREE));
    await advance(1000);
    expect(editorContent).toBe(THREE);
    if (!base) return;
    expect(mocks.updateNotes).toHaveBeenLastCalledWith("rec-1", THREE, base);

    // Refused for good, it stays in the editor, and so does what it was edited from.
    mocks.updateNotes.mockRejectedValue(refusedWith(422, "The notes are too long."));
    act(() => typeInEditor(`${THREE} At noon.`));
    await advance(1000);
    act(() => typeInEditor(`${THREE} At ten.`));
    await advance(1000);
    expect(mocks.updateNotes).toHaveBeenLastCalledWith("rec-1", `${THREE} At ten.`, base);
  });

  it("goes on with text typed just before the layout changes, and lets go of it once saved", async () => {
    const page = render(<NotesPage />);
    await advance(0);
    const save = deferred<unknown>();
    mocks.updateNotes.mockReturnValueOnce(save.promise).mockResolvedValue(saved(ONE, "rev-a"));
    act(() => typeInEditor(TWO));

    page.rerender(<NotesPage layout="narrow" />);
    expect(editorContent).toBe(TWO);
    // Taken out again while they are on their way: the server has yet to hear.
    act(() => typeInEditor(ONE));
    mocks.getRecording.mockResolvedValueOnce(withNotes(TWO, "rev-b", 1)).mockResolvedValue(withNotes(ONE, "rev-a", 2));
    await act(async () => save.resolve(saved(TWO, "rev-b")));
    await advance(1000);
    expect(mocks.updateNotes.mock.calls).toEqual([["rec-1", TWO, "rev-a"], ["rec-1", ONE, "rev-b"]]);

    mocks.getRecordingIfChanged.mockResolvedValue({ recording: withNotes("Bob's notes", "rev-bob", 3), etag: null });
    await advance(IDLE_RECORDING_POLL_INTERVAL_MS);
    expect(editorContent).toBe("Bob's notes");
  });

  it("shows text that waits while the meeting is processed, and goes on with it afterwards", async () => {
    render(<NotesPage />);
    await advance(0);
    mocks.updateNotes.mockRejectedValue(busy());
    act(() => typeInEditor(TWO));
    mocks.getRecording.mockResolvedValue({ ...withNotes(ONE, "rev-a", 1), status: RecordingStatus.PROCESSING });
    await advance(1000);
    expect(screen.queryByTitle("Undo")).not.toBeInTheDocument();
    expect(editorContent).toBe(TWO);

    mocks.updateNotes.mockRejectedValue(conflict("Generated notes", "rev-new"));
    mocks.getRecording.mockResolvedValue(withNotes("Generated notes", "rev-new", 2));
    mocks.getRecordingIfChanged.mockResolvedValue({ recording: withNotes("Generated notes", "rev-new", 2), etag: null });
    await advance(NOTES_RETRY_MS);
    await advance(0);
    expect(screen.getByTitle("Undo")).toBeInTheDocument();
    expect(editorContent).toBe(TWO);
  });

  it("leaves what is being typed when an undo turns out to be in conflict", async () => {
    render(<NotesPage />);
    await advance(0);
    mocks.updateNotes.mockResolvedValueOnce(saved(TWO, "rev-b"));
    act(() => typeInEditor(TWO));
    await advance(1000);
    let refuse: () => void = () => undefined;
    mocks.updateNotes.mockImplementation(() => new Promise((_, reject) => {
      refuse = () => reject(conflict("Bob's notes", "rev-bob"));
    }));
    fireEvent.click(screen.getByTitle("Undo"));
    await advance(0);

    act(() => typeInEditor(THREE));
    await act(async () => refuse());

    expect(editorContent).toBe(THREE);
  });

  it("shows what Undo would put back while it is in conflict, until the user has chosen", async () => {
    render(<NotesPage />);
    await advance(0);
    mocks.updateNotes.mockResolvedValueOnce(saved(TWO, "rev-b"));
    mocks.getRecording.mockResolvedValue(withNotes(TWO, "rev-b", 1));
    act(() => typeInEditor(TWO));
    await advance(1000);
    mocks.updateNotes.mockRejectedValue(conflict("Bob's notes", "rev-bob"));

    await act(async () => { fireEvent.click(screen.getByTitle("Undo")); });
    expect(editorContent).toBe(ONE);

    mocks.getRecording.mockResolvedValue(withNotes("Bob's notes", "rev-bob", 2));
    await act(async () => { mocks.notify.mock.lastCall![0].actions[0].onClick(); });
    expect(editorContent).toBe("Bob's notes");
  });
});
