import { act, cleanup, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import NotesView from "@/components/NotesView";
import { ClientStatus, RecordingStatus, type Recording } from "@/types";
import { useRecordingDetail } from "./useRecordingDetail";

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

function NotesPage() {
  const page = useRecordingDetail({ params });
  if (!page.recording) return null;
  return <NotesView
    recordingId="rec-1"
    notes={page.recording.transcript?.notes || null}
    notesRevision={page.recording.transcript?.notes_revision}
    onNotesChange={page.handleNotesChange}
    onGenerateNotes={vi.fn()}
    onFindAndReplace={vi.fn()}
    onUndo={vi.fn()}
    onRedo={vi.fn()}
    canUndo={false}
    canRedo={false}
    isGenerating={false}
    onExport={vi.fn()}
  />;
}

const advance = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });

const ONE = "Alice Example will send the plan.";
const TWO = `${ONE}\n\nBob Example books the room.`;
const THREE = `${TWO} On Friday.`;

describe("a notes save slower than the autosave debounce", () => {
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
});
