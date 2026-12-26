import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { forgetNoteOutboxes } from "@/lib/notes/noteOutboxes";
import type { NotificationAction } from "@/lib/notificationStore";
import { noteSessionRefusal, noteSignedIn, resetSessionForTests } from "@/lib/session";
import {
  ClientStatus, RecordingStatus, type Recording, type TimelineNote, type TranscriptUtteranceList,
} from "@/types";
import { IDLE_RECORDING_POLL_INTERVAL_MS, useRecordingDetail } from "./useRecordingDetail";
import { NOTES_RETRY_MS } from "./useUnsavedNotes";

// A shared meeting's notes can be edited by several people. Each save sends
// the revision it started from; a save refused as a conflict is not lost
// silently, and the user picks between the other version and theirs.
const mocks = vi.hoisted(() => ({
  getRecording: vi.fn(), getRecordingIfChanged: vi.fn(), getTranscript: vi.fn(),
  updateSpeaker: vi.fn(), updateNotes: vi.fn(), updateSpeakerColor: vi.fn(), notify: vi.fn(),
  dismissToast: vi.fn(),
  router: { push: vi.fn(), refresh: vi.fn() },
  navigation: { activePanel: "transcript", chatPanelHeight: 30, setChatPanelHeight: vi.fn(), setActivePanel: vi.fn() },
  notes: [] as TimelineNote[],
}));

vi.mock("next/navigation", () => ({ useRouter: () => mocks.router }));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/api")>(),
  getRecording: (...args: unknown[]) => mocks.getRecording(...args),
  getRecordingIfChanged: (...args: unknown[]) => mocks.getRecordingIfChanged(...args),
  getTranscriptUtterances: (...args: unknown[]) => mocks.getTranscript(...args),
  updateSpeaker: (...args: unknown[]) => mocks.updateSpeaker(...args),
  updateNotes: (...args: unknown[]) => mocks.updateNotes(...args),
  updateSpeakerColor: (...args: unknown[]) => mocks.updateSpeakerColor(...args),
  getGlobalSpeakers: async () => [], getSettings: async () => ({}),
}));
vi.mock("@/lib/api/transcript", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/api/transcript")>(),
  getTranscriptUtterances: (...args: unknown[]) => mocks.getTranscript(...args),
}));
vi.mock("@/lib/notificationStore", () => ({ useNotificationStore: () => ({
  addNotification: mocks.notify, dismissToast: mocks.dismissToast,
}) }));
vi.mock("@/lib/store", () => ({ useNavigationStore: () => mocks.navigation }));
vi.mock("@/lib/notes/useNoteOutbox", () => ({ useRecordingNotes: () => mocks.notes }));
vi.mock("@/lib/notes/useNoteEdits", () => ({ useNoteEdits: () => ({}) }));
vi.mock("@/components/recordings/_hooks/useRecordingActions", () => ({ useRecordingActions: () => ({}) }));
vi.mock("@/components/ViewportDensityProvider", () => ({
  useViewportDensity: () => ({ isCompact: false, isMobile: false }),
}));

const recording = (changeSequence: number, overrides: Partial<Recording> = {}): Recording => ({
  id: "rec-1", created_at: "2026-11-01T10:00:00Z", updated_at: "2026-11-01T10:00:00Z",
  name: "Weekly sync", meeting_uid: "meeting-1", status: RecordingStatus.PROCESSED,
  client_status: ClientStatus.IDLE, has_audio: true, has_proxy: true, speakers: [],
  upload_progress: 100, processing_progress: 100, is_archived: false, is_deleted: false,
  transcript: {
    id: 1, created_at: "2026-11-01", updated_at: "2026-11-01", recording_id: "rec-1", segments: [],
    change_sequence: changeSequence, notes: "Alice Example will send the plan.", notes_revision: "rev-a",
  },
  ...overrides,
});

const utterances = (text: string, revision: number): TranscriptUtteranceList => ({
  recording_id: "rec-1", revision, speakers: [], tombstones: [],
  utterances: [{ id: "u1", start: 0, end: 1, text, speaker: "SPEAKER_00", revision, provisional: false, locked: false }],
});

const params = Promise.resolve({ id: "rec-1" });
const advance = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
const mount = async (options?: { reactStrictMode: boolean }) => {
  const hook = renderHook(() => useRecordingDetail({ params }), options);
  await advance(0);
  return hook;
};

const withNotes = (changeSequence: number, notes: string, revision: string): Recording => ({
  ...recording(changeSequence),
  transcript: { ...recording(changeSequence).transcript!, notes, notes_revision: revision },
});

const conflict = (notes: string, revision: string) => Object.assign(new Error("conflict"), {
  response: { status: 409, data: { detail: { code: "notes_conflict", notes, notes_revision: revision } } },
});
const refusedWith = (status: number, detail?: string) => Object.assign(new Error(`status ${status}`), {
  response: { status, data: { detail } },
});
const busy = () => Object.assign(new Error("busy"), {
  response: { status: 409, data: { detail: { code: "notes_busy", message: "Notes are being generated." } } },
});
const generating = () => {
  const running = recording(1);
  running.transcript!.notes_status = "generating";
  return running;
};
type Page = Awaited<ReturnType<typeof mount>>;
/** Sends typed notes, and gives how the save ended once it has. */
const type = async ({ result }: Page, notes: string) => {
  const ended = vi.fn();
  await act(async () => {
    void result.current.handleNotesChange(notes).then(ended);
    await vi.advanceTimersByTimeAsync(0);
  });
  return ended;
};
const undo = ({ result }: Page) => act(async () => {
  void result.current.handleNotesUndo();
  await vi.advanceTimersByTimeAsync(0);
});
const press = (label: string) => act(async () => {
  const shown = mocks.notify.mock.calls.map(([payload]) => payload.actions ?? []).flat();
  shown.findLast((action: NotificationAction) => action.label === label).onClick();
  await vi.advanceTimersByTimeAsync(0);
});
const labels = () => lastNotice().actions.map(({ label }: NotificationAction) => label);
/** Whether the page asks before it is closed. */
const asksBeforeLeaving = () =>
  !window.dispatchEvent(new Event("beforeunload", { cancelable: true }));
const lastNotice = () => mocks.notify.mock.lastCall?.[0];
const NOTICE_ID = "notes-not-saved";
const GIVEN_BACK_ID = "given-back";

describe("saving notes someone else may also be editing", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.spyOn(console, "error").mockImplementation(() => {});
    mocks.getRecording.mockReset().mockResolvedValue(recording(0));
    mocks.getRecordingIfChanged.mockReset().mockResolvedValue(null);
    mocks.getTranscript.mockReset().mockResolvedValue(utterances("Original", 1));
    mocks.updateNotes.mockReset();
    mocks.notify.mockReset().mockReturnValue(GIVEN_BACK_ID);
    mocks.dismissToast.mockReset();
    mocks.notes = [];
  });
  afterEach(() => {
    cleanup();
    forgetNoteOutboxes();
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    resetSessionForTests();
  });

  it("sends each save from the revision the last one left", async () => {
    mocks.updateNotes
      .mockResolvedValueOnce({ notes: "One", notes_revision: "rev-b", status: "ok" })
      .mockResolvedValueOnce({ notes: "Two", notes_revision: "rev-c", status: "ok" });
    const hook = await mount();

    await act(async () => {
      // Two quick saves: the second waits for the first and builds on it.
      void hook.result.current.handleNotesChange("One");
      await hook.result.current.handleNotesChange("Two");
    });

    expect(mocks.updateNotes.mock.calls).toEqual([
      ["rec-1", "One", "rev-a"],
      ["rec-1", "Two", "rev-b"],
    ]);
    expect(mocks.notify).not.toHaveBeenCalled();
  });

  it("sends the base the editor's text was edited from, read when the save runs", async () => {
    mocks.updateNotes.mockResolvedValueOnce({ notes: "Mine", notes_revision: "rev-c", status: "ok" });
    const hook = await mount();
    let editorBase = "rev-from-editor";

    await act(async () => {
      const pending = hook.result.current.handleNotesChange("Mine", () => editorBase);
      editorBase = "rev-moved-later";
      await pending;
    });

    // The page has since loaded rev-a from a poll; the editor's base wins.
    expect(mocks.updateNotes.mock.calls).toEqual([["rec-1", "Mine", "rev-moved-later"]]);
  });

  it("offers the new notes or mine when someone else saved first", async () => {
    mocks.updateNotes
      .mockRejectedValueOnce(conflict("Bob's notes", "rev-bob"))
      .mockResolvedValueOnce({ notes: "Mine", notes_revision: "rev-mine", status: "ok" });
    const hook = await mount();

    const ended = await type(hook, "Mine");

    expect(labels()).toEqual(["Show the new notes", "Keep mine"]);
    expect(mocks.notify).toHaveBeenCalledTimes(1);
    // A run may have changed them, so it does not say who did.
    expect(lastNotice().message).toMatch(/^The notes changed while you were editing/);

    await press("Keep mine");
    // Keeping mine saves it again, now over the version it was shown.
    expect(mocks.updateNotes).toHaveBeenLastCalledWith("rec-1", "Mine", "rev-bob");
    expect(ended).toHaveBeenCalledWith({ status: "saved", revision: "rev-mine" });
  });

  it("holds the text until a choice is made, without sending it, and until Keep mine has saved it", async () => {
    mocks.updateNotes.mockRejectedValue(conflict("Bob's notes", "rev-bob"));
    const hook = await mount();
    await type(hook, "Mine");

    await advance(100 * NOTES_RETRY_MS);
    expect(mocks.updateNotes).toHaveBeenCalledTimes(1);
    expect(hook.result.current.unsavedNotes?.notes).toBe("Mine");
    expect(asksBeforeLeaving()).toBe(true);
    // Without a choice the notice cannot be closed.
    expect(lastNotice()).toMatchObject({ persistent: true, mustChoose: true });

    mocks.updateNotes.mockRejectedValue(refusedWith(502));
    await press("Keep mine");
    expect(lastNotice().message).toMatch(/server could not save it/);
    expect(hook.result.current.unsavedNotes?.notes).toBe("Mine");
    expect(asksBeforeLeaving()).toBe(true);

    // Mine was chosen over Bob's notes, and so is what is typed on from it.
    await type(hook, "Mine and more");
    mocks.updateNotes.mockReset().mockResolvedValue({ notes: "", notes_revision: "rev-c", status: "ok" });
    await advance(NOTES_RETRY_MS);
    expect(mocks.updateNotes.mock.calls).toEqual([["rec-1", "Mine and more", "rev-bob"]]);
    expect(hook.result.current.unsavedNotes).toBeNull();
    expect(asksBeforeLeaving()).toBe(false);
  });

  it("keeps as mine what was typed on since", async () => {
    mocks.updateNotes.mockRejectedValue(conflict("Bob's notes", "rev-bob"));
    const hook = await mount();
    const replaced = await type(hook, "Mine");
    await type(hook, "Mine and more");
    expect(replaced).toHaveBeenCalledWith({ status: "superseded" });

    await press("Keep mine");

    expect(mocks.updateNotes).toHaveBeenLastCalledWith("rec-1", "Mine and more", "rev-bob");
  });

  it.each([
    ["Keep mine", "rev-bob-3", "Mine and more"],
    ["Show the new notes", "rev-bob-2", "Bob's third notes"],
  ])("%s goes by the notes of the latest conflict", async (label, base, shown) => {
    const hook = await mount();
    mocks.updateNotes.mockRejectedValueOnce(conflict("Bob's notes", "rev-bob"))
      .mockRejectedValueOnce(conflict("Bob's second notes", "rev-bob-2"))
      .mockRejectedValueOnce(conflict("Bob's third notes", "rev-bob-3"))
      .mockResolvedValue({ notes: "Mine and more", notes_revision: "rev-c", status: "ok" });
    await type(hook, "Mine");
    await type(hook, "Mine and more");
    await press("Keep mine");
    expect(mocks.updateNotes).toHaveBeenLastCalledWith("rec-1", "Mine and more", "rev-bob-2");
    mocks.getRecording.mockRejectedValue(new Error("offline"));

    await press(label);

    expect(mocks.updateNotes).toHaveBeenLastCalledWith("rec-1", "Mine and more", base);
    expect(hook.result.current.recording?.transcript?.notes).toBe(shown);
  });

  it("asks again when the choice is made while newer text is on its way", async () => {
    mocks.updateNotes.mockRejectedValueOnce(conflict("Bob's notes", "rev-bob"));
    const hook = await mount();
    await type(hook, "Mine");
    let refuse: () => void = () => undefined;
    mocks.updateNotes.mockImplementation(() => new Promise((_, reject) => {
      refuse = () => reject(conflict("Bob's notes", "rev-bob"));
    }));
    const ended = await type(hook, "Mine and more");

    await press("Show the new notes");
    expect(ended).not.toHaveBeenCalled();
    expect(hook.result.current.unsavedNotes?.notes).toBe("Mine and more");

    mocks.notify.mockClear();
    await act(async () => { refuse(); });
    expect(labels()).toEqual(["Show the new notes", "Keep mine"]);
  });

  it("goes on from its own save when only the answer was lost", async () => {
    mocks.updateNotes.mockRejectedValueOnce(new Error("Network Error"))
      .mockRejectedValueOnce(conflict("A one", "rev-b"))
      .mockResolvedValueOnce({ notes: "A one two", notes_revision: "rev-c", status: "ok" });
    const hook = await mount();
    await type(hook, "A one");
    const ended = await type(hook, "A one two");

    expect(mocks.updateNotes.mock.calls).toEqual([
      ["rec-1", "A one", "rev-a"], ["rec-1", "A one two", "rev-a"], ["rec-1", "A one two", "rev-b"],
    ]);
    expect(ended).toHaveBeenCalledWith({ status: "saved", revision: "rev-c" });
    expect(mocks.notify).toHaveBeenCalledTimes(1);
  });

  it("asks when somebody else has put back what this tab saved earlier", async () => {
    mocks.updateNotes.mockResolvedValueOnce({ notes: "A one", notes_revision: "rev-b", status: "ok" })
      .mockResolvedValueOnce({ notes: "A two", notes_revision: "rev-c", status: "ok" })
      .mockRejectedValueOnce(conflict("A one", "rev-b"));
    const hook = await mount();
    mocks.getRecording.mockRejectedValue(new Error("offline"));
    await type(hook, "A one");
    await type(hook, "A two");
    await type(hook, "A three");

    expect(mocks.updateNotes).toHaveBeenLastCalledWith("rec-1", "A three", "rev-c");
    expect(labels()).toEqual(["Show the new notes", "Keep mine"]);
  });

  /** The next poll finds these notes, saved by somebody else. */
  const poll = async (changeSequence: number, notes: string, revision: string) => {
    mocks.getRecordingIfChanged.mockResolvedValueOnce({
      recording: withNotes(changeSequence, notes, revision), etag: null,
    });
    await advance(IDLE_RECORDING_POLL_INTERVAL_MS);
  };

  it("asks when somebody else has undone this tab's save, then put it back", async () => {
    const before = recording(0).transcript!.notes!;
    mocks.updateNotes.mockResolvedValueOnce({ notes: "A one", notes_revision: "rev-b", status: "ok" })
      .mockRejectedValueOnce(conflict("A one", "rev-b"));
    const hook = await mount();
    mocks.getRecording.mockResolvedValue(withNotes(1, "A one", "rev-b"));
    await type(hook, "A one");
    await poll(2, before, "rev-a");

    await type(hook, "A mine");

    expect(mocks.updateNotes).toHaveBeenLastCalledWith("rec-1", "A mine", "rev-a");
    expect(mocks.updateNotes).toHaveBeenCalledTimes(2);
    expect(labels()).toEqual(["Show the new notes", "Keep mine"]);
  });

  it.each([
    ["for good", () => refusedWith(422, "Too long")],
    ["by a run", busy],
    ["for newer notes", () => conflict("Bob's notes", "rev-bob")],
  ])("does not take text that was refused %s for its own when somebody else saves the same", async (_, refusal) => {
    mocks.updateNotes.mockRejectedValueOnce(refusal())
      .mockRejectedValueOnce(conflict("The plan", "rev-bob-2"));
    const hook = await mount();
    const typed = () => "rev-a";
    await act(async () => { void hook.result.current.handleNotesChange("The plan", typed); await vi.advanceTimersByTimeAsync(0); });

    await act(async () => { void hook.result.current.handleNotesChange("The plan, mine", typed); await vi.advanceTimersByTimeAsync(0); });

    expect(mocks.updateNotes).toHaveBeenCalledTimes(2);
    expect(hook.result.current.unsavedNotes?.notes).toBe("The plan, mine");
  });

  it("sends text typed on somebody else's notes over those, though an undo was refused meanwhile", async () => {
    mocks.updateNotes.mockResolvedValueOnce({ notes: "Mine", notes_revision: "rev-mine", status: "ok" })
      .mockRejectedValueOnce(conflict("Bob's notes", "rev-bob"))
      .mockResolvedValueOnce({ notes: "Bob's notes and mine", notes_revision: "rev-c", status: "ok" });
    const hook = await mount();
    await type(hook, "Mine");
    await undo(hook);

    await act(async () => { await hook.result.current.handleNotesChange("Bob's notes and mine", () => "rev-bob"); });

    expect(mocks.updateNotes).toHaveBeenLastCalledWith("rec-1", "Bob's notes and mine", "rev-bob");
    expect(hook.result.current.unsavedNotes).toBeNull();
  });

  it("does not ask about text typed while its own undo was saved", async () => {
    mocks.updateNotes.mockResolvedValueOnce({ notes: "Mine", notes_revision: "rev-mine", status: "ok" })
      .mockResolvedValueOnce({ notes: "Before", notes_revision: "rev-undone", status: "ok" })
      .mockRejectedValueOnce(conflict("Alice Example will send the plan.", "rev-undone"))
      .mockResolvedValueOnce({ notes: "Mine and more", notes_revision: "rev-c", status: "ok" });
    const hook = await mount();
    await type(hook, "Mine");
    await undo(hook);

    // The editor still holds the text it was typed into, and that text's revision.
    await act(async () => { await hook.result.current.handleNotesChange("Mine and more", () => "rev-mine"); });

    expect(mocks.updateNotes).toHaveBeenLastCalledWith("rec-1", "Mine and more", "rev-undone");
    expect(mocks.notify).not.toHaveBeenCalled();
  });

  it("loads the other version when the user chooses it", async () => {
    mocks.updateNotes.mockRejectedValueOnce(conflict("Bob's notes", "rev-bob"));
    const hook = await mount();
    const ended = await type(hook, "Mine");
    // The answer to the save had their notes, so a failed read does not matter.
    mocks.getRecording.mockRejectedValue(new Error("offline"));

    await press("Show the new notes");

    expect(hook.result.current.recording?.transcript?.notes).toBe("Bob's notes");
    expect(ended).toHaveBeenCalledWith({ status: "theirs" });
    expect(mocks.updateNotes).toHaveBeenCalledTimes(1);
    expect(asksBeforeLeaving()).toBe(false);
  });

  it("checks an undo against this tab's own last save, not a later poll", async () => {
    mocks.updateNotes
      .mockResolvedValueOnce({ notes: "Mine", notes_revision: "rev-mine", status: "ok" })
      .mockRejectedValueOnce(conflict("Bob's notes", "rev-bob"));
    const hook = await mount();
    mocks.getRecording.mockResolvedValue(withNotes(1, "Mine", "rev-mine"));
    await act(async () => { await hook.result.current.handleNotesChange("Mine"); });

    // A poll then loads Bob's edit, saved after that.
    mocks.getRecordingIfChanged.mockResolvedValue({ recording: withNotes(2, "Bob's notes", "rev-bob"), etag: null });
    await advance(IDLE_RECORDING_POLL_INTERVAL_MS);
    expect(hook.result.current.recording?.transcript?.notes_revision).toBe("rev-bob");

    await undo(hook);

    // Putting back the text from before "Mine" would drop Bob's edit, so the
    // undo is checked against rev-mine and refused, with the usual choices.
    expect(mocks.updateNotes).toHaveBeenLastCalledWith(
      "rec-1", "Alice Example will send the plan.", "rev-mine",
    );
    expect(labels()).toEqual(["Show the new notes", "Keep mine"]);

    // The undo stays available however that ends: typed over, or given up.
    mocks.updateNotes.mockRejectedValueOnce(conflict("Bob's notes", "rev-bob"));
    await type(hook, "Mine and more");
    expect(labels()).toEqual(["Show the new notes", "Keep mine"]);
    mocks.updateNotes.mockResolvedValueOnce({ notes: "Mine and more", notes_revision: "rev-c", status: "ok" });
    await press("Keep mine");
    expect(hook.result.current.canUndoNotes).toBe(true);
    mocks.updateNotes.mockRejectedValueOnce(conflict("Bob's later notes", "rev-bob-2"));
    await undo(hook);
    expect(mocks.updateNotes).toHaveBeenLastCalledWith("rec-1", "Bob's notes", "rev-c");
    await press("Show the new notes");
    expect(hook.result.current.canUndoNotes).toBe(true);
    expect(hook.result.current.canRedoNotes).toBe(false);
  });

  it("checks a redo against the revision its undo left", async () => {
    mocks.updateNotes
      .mockResolvedValueOnce({ notes: "Mine", notes_revision: "rev-mine", status: "ok" })
      .mockResolvedValueOnce({ notes: "Alice Example will send the plan.", notes_revision: "rev-undone", status: "ok" })
      .mockRejectedValueOnce(conflict("Bob's notes", "rev-bob"));
    const hook = await mount();
    mocks.getRecording.mockResolvedValue(withNotes(1, "Mine", "rev-mine"));
    await act(async () => { await hook.result.current.handleNotesChange("Mine"); });
    await act(async () => { await hook.result.current.handleNotesUndo(); });

    mocks.getRecordingIfChanged.mockResolvedValue({ recording: withNotes(3, "Bob's notes", "rev-bob"), etag: null });
    await advance(IDLE_RECORDING_POLL_INTERVAL_MS);
    expect(hook.result.current.recording?.transcript?.notes_revision).toBe("rev-bob");
    await act(async () => {
      void hook.result.current.handleNotesRedo();
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(mocks.updateNotes).toHaveBeenLastCalledWith("rec-1", "Mine", "rev-undone");
    expect(labels()).toEqual(["Show the new notes", "Keep mine"]);
  });

  it("keeps a save made while the notes are being generated, and sends it once they are", async () => {
    mocks.updateNotes.mockRejectedValue(busy());
    // Somebody else started the run, so this page has not heard of it yet.
    const hook = await mount();
    mocks.getRecording.mockResolvedValue(generating());

    const replaced = await type(hook, "One");
    await type(hook, "One and two");

    expect(replaced).toHaveBeenCalledWith({ status: "superseded" });
    expect(labels()).toEqual(["Try again"]);
    expect(mocks.updateNotes).toHaveBeenCalledTimes(2);

    mocks.updateNotes.mockReset().mockRejectedValue(conflict("Generated notes", "rev-new"));
    mocks.getRecording.mockResolvedValue(withNotes(2, "Generated notes", "rev-new"));
    await advance(IDLE_RECORDING_POLL_INTERVAL_MS);

    // The latest text only, from the notes it was typed into. The run wrote
    // new ones, so the user picks between the two.
    expect(mocks.updateNotes.mock.calls).toEqual([["rec-1", "One and two", "rev-a"]]);
    expect(labels()).toEqual(["Show the new notes", "Keep mine"]);
  });

  it("keeps the text that waits when Undo is asked for, and says when a run refuses one", async () => {
    mocks.updateNotes.mockRejectedValue(busy());
    const hook = await mount();
    mocks.getRecording.mockResolvedValue(generating());
    await type(hook, "Mine");

    await undo(hook);

    // Nothing older was sent in its place, and the button is off.
    expect(mocks.updateNotes.mock.calls).toEqual([["rec-1", "Mine", "rev-a"]]);
    expect(hook.result.current.canUndoNotes).toBe(false);

    mocks.updateNotes.mockReset().mockResolvedValue({ notes: "Mine", notes_revision: "rev-b", status: "ok" });
    mocks.getRecording.mockResolvedValue(withNotes(2, "Mine", "rev-b"));
    await advance(IDLE_RECORDING_POLL_INTERVAL_MS);
    expect(mocks.updateNotes.mock.calls).toEqual([["rec-1", "Mine", "rev-a"]]);
    expect(hook.result.current.canUndoNotes).toBe(true);

    // A run this page has not heard of: the undo is not kept for later.
    mocks.updateNotes.mockReset().mockRejectedValue(busy());
    await undo(hook);
    expect(lastNotice()).toEqual({ type: "error", message: "Notes are being generated." });
    await advance(NOTES_RETRY_MS);
    expect(mocks.updateNotes).toHaveBeenCalledTimes(1);
    expect(hook.result.current.canUndoNotes).toBe(true);
  });

  it.each([
    ["ended before the page looked", () => Promise.resolve(recording(1))],
    ["could not be read", () => Promise.reject(new Error("offline"))],
  ])("sends the text again by itself when the run %s", async (_, read) => {
    mocks.updateNotes.mockRejectedValueOnce(busy());
    const hook = await mount();
    mocks.getRecording.mockImplementation(read);
    await type(hook, "Mine");
    mocks.updateNotes.mockResolvedValue({ notes: "Mine", notes_revision: "rev-b", status: "ok" });

    await advance(NOTES_RETRY_MS);

    expect(mocks.updateNotes).toHaveBeenCalledTimes(2);
    expect(mocks.dismissToast).toHaveBeenCalledWith(NOTICE_ID);
    expect(asksBeforeLeaving()).toBe(false);
  });

  it("goes on waiting when the server fails, until the text is saved", async () => {
    mocks.updateNotes.mockRejectedValueOnce(busy());
    const hook = await mount();
    await type(hook, "Mine");
    mocks.updateNotes.mockRejectedValue(refusedWith(500));

    await advance(NOTES_RETRY_MS);
    expect(mocks.updateNotes).toHaveBeenCalledTimes(2);
    expect(lastNotice()).toMatchObject({ id: NOTICE_ID, persistent: true });
    expect(lastNotice().message).toMatch(/server could not save it/);
    expect(asksBeforeLeaving()).toBe(true);

    // What was typed since goes with it.
    await type(hook, "Mine and more");
    expect(asksBeforeLeaving()).toBe(true);
    mocks.updateNotes.mockReset().mockResolvedValue({ notes: "", notes_revision: "rev-b", status: "ok" });
    await advance(4 * NOTES_RETRY_MS);
    expect(mocks.updateNotes.mock.calls).toEqual([["rec-1", "Mine and more", "rev-a"]]);
    expect(asksBeforeLeaving()).toBe(false);
  });

  it.each([
    [403, "You can only view this meeting."],
    [404, "Recording not found"],
    [422, "The notes are too long."],
  ])("gives the text back once when %i refuses it for good", async (status, reason) => {
    mocks.updateNotes.mockRejectedValueOnce(busy()).mockRejectedValue(refusedWith(status, reason));
    const hook = await mount();
    const ended = await type(hook, "Mine");

    await advance(100 * NOTES_RETRY_MS);

    expect(mocks.updateNotes).toHaveBeenCalledTimes(2);
    expect(ended).toHaveBeenCalledWith({ status: "failed" });
    expect(lastNotice()).toMatchObject({ type: "warning", persistent: true });
    expect(lastNotice().message).toContain(`was not saved. ${reason}`);
    expect(labels()).toEqual(["Copy the notes"]);
    // The page works again.
    expect(hook.result.current.unsavedNotes).toBeNull();
    expect(hook.result.current.canUndoNotes).toBe(true);
  });

  it("reads the meeting again once a save is refused, for what the user may still do", async () => {
    mocks.updateNotes.mockRejectedValue(refusedWith(403, "You can only view this meeting."));
    const hook = await mount();
    mocks.getRecording.mockResolvedValue(recording(1, { access: "view" }));

    await type(hook, "Mine");

    expect(hook.result.current.recording?.access).toBe("view");
  });

  it("keeps the text while the browser is signed in as somebody else", async () => {
    const hook = await mount();
    act(() => noteSignedIn({ id: 1, username: "alice", force_password_change: false }));
    mocks.updateNotes.mockImplementation(async () => {
      // Another tab signed in as Bob, whom this meeting is not shared with.
      noteSignedIn({ id: 2, username: "bob", force_password_change: false });
      throw refusedWith(404, "Recording not found");
    });
    const ended = await type(hook, "Mine");
    expect(ended).not.toHaveBeenCalled();

    mocks.updateNotes.mockReset().mockResolvedValue({ notes: "Mine", notes_revision: "rev-b", status: "ok" });
    await act(async () => {
      noteSignedIn({ id: 1, username: "alice", force_password_change: false });
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(ended).toHaveBeenCalledWith({ status: "saved", revision: "rev-b" });
  });

  it("keeps the page through an ended session, and sends the text once the user is back", async () => {
    const hook = await mount();
    act(() => noteSignedIn({ id: 1, username: "alice", force_password_change: false }));
    let heldInPlace = false;
    mocks.updateNotes.mockImplementation(async () => {
      // As the API client does: the page would load the sign-in page otherwise.
      heldInPlace = noteSessionRefusal(refusedWith(401));
      throw refusedWith(401);
    });
    await type(hook, "Mine");
    expect(heldInPlace).toBe(true);

    await advance(10 * NOTES_RETRY_MS);
    expect(mocks.updateNotes).toHaveBeenCalledTimes(1);

    mocks.updateNotes.mockReset().mockResolvedValue({ notes: "Mine", notes_revision: "rev-b", status: "ok" });
    await act(async () => {
      noteSignedIn({ id: 1, username: "alice", force_password_change: false });
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(mocks.updateNotes).toHaveBeenCalledTimes(1);
    expect(asksBeforeLeaving()).toBe(false);
  });

  it.each([
    ["a run", busy(), "generated when you left its page"],
    ["the server", refusedWith(503), "server could not save it"],
    ["newer notes", conflict("Bob's notes", "rev-bob"), "before you chose which to keep"],
  ])("gives the text back when the user leaves while %s keeps it", async (_, refusal, reason) => {
    mocks.updateNotes.mockRejectedValue(refusal);
    const hook = await mount({ reactStrictMode: true });
    await type(hook, "Mine");
    expect(mocks.notify).toHaveBeenCalledTimes(1);

    hook.unmount();
    await advance(100 * NOTES_RETRY_MS);

    expect(mocks.updateNotes).toHaveBeenCalledTimes(1);
    expect(mocks.dismissToast).toHaveBeenCalledWith(NOTICE_ID);
    expect(mocks.notify).toHaveBeenCalledTimes(2);
    expect(lastNotice().message).toContain(reason);
    // The notice has the only copy: an ended session must not reload the page.
    expect(asksBeforeLeaving()).toBe(true);
    expect(noteSessionRefusal(refusedWith(401))).toBe(true);
    lastNotice().onClose();
    expect(asksBeforeLeaving()).toBe(false);
    expect(noteSessionRefusal(refusedWith(401))).toBe(false);
  });

  it("closes the notice with the text only once the text is copied", async () => {
    mocks.updateNotes.mockRejectedValue(refusedWith(422, "The notes are too long."));
    const hook = await mount();
    await type(hook, "Mine");
    const notice = lastNotice();
    const writeText = vi.fn().mockRejectedValueOnce(new Error("NotAllowedError")).mockResolvedValue(undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });

    expect(notice.actions[0].dismisses).toBe(false);
    await press("Copy the notes");
    expect(lastNotice()).toMatchObject({ type: "error", message: expect.stringMatching(/could not be copied/) });
    expect(mocks.dismissToast).not.toHaveBeenCalled();
    expect(asksBeforeLeaving()).toBe(true);

    await press("Copy the notes");
    expect(writeText).toHaveBeenLastCalledWith("Mine");
    expect(mocks.dismissToast).toHaveBeenCalledWith(GIVEN_BACK_ID);
    expect(asksBeforeLeaving()).toBe(false);
  });

  it.each([
    ["gives the text back", () => Promise.reject(refusedWith(500)), ["Copy the notes"]],
    ["says nothing", () => Promise.resolve({ notes: "Mine", notes_revision: "rev-b", status: "ok" }), null],
  ])("%s when the answer to a retry arrives after the user left", async (_, answer, offered) => {
    mocks.updateNotes.mockRejectedValueOnce(busy());
    const hook = await mount();
    await type(hook, "Mine");
    mocks.notify.mockReset();
    let arrive: () => void = () => undefined;
    mocks.updateNotes.mockImplementation(() => new Promise<void>((resolve) => { arrive = resolve; }).then(answer));
    await advance(NOTES_RETRY_MS);
    hook.unmount();

    arrive();
    await advance(100 * NOTES_RETRY_MS);

    expect(mocks.updateNotes).toHaveBeenCalledTimes(2);
    expect(mocks.notify.mock.calls.map(([{ actions }]) => actions.map(({ label }: NotificationAction) => label)))
      .toEqual(offered ? [offered] : []);
  });

  it("counts a save as one when only its answer was lost", async () => {
    mocks.updateNotes.mockRejectedValueOnce(new Error("Network Error")).mockRejectedValueOnce(conflict("Mine", "rev-b"));
    const hook = await mount();
    const ended = await type(hook, "Mine");

    await advance(NOTES_RETRY_MS);

    expect(ended).toHaveBeenCalledWith({ status: "saved", revision: "rev-b" });
    expect(mocks.notify).toHaveBeenCalledTimes(1);
  });

  it("counts a save as one when the notes cannot be read back", async () => {
    mocks.updateNotes.mockRejectedValueOnce(busy())
      .mockResolvedValueOnce({ notes: "Mine", notes_revision: "rev-b", status: "ok" })
      .mockResolvedValueOnce({ notes: "Before", notes_revision: "rev-c", status: "ok" });
    const hook = await mount();
    mocks.getRecording.mockRejectedValue(new Error("offline"));
    const ended = await type(hook, "Mine");
    mocks.notify.mockReset();

    await advance(NOTES_RETRY_MS);
    // An editor that opens now opens on the saved notes.
    expect(ended).toHaveBeenCalledWith({ status: "saved", revision: "rev-b" });
    expect(hook.result.current.unsavedNotes).toBeNull();
    expect(hook.result.current.recording?.transcript?.notes).toBe("Mine");

    await undo(hook);
    expect(mocks.notify).not.toHaveBeenCalled();
    expect(hook.result.current.canUndoNotes).toBe(false);
    expect(hook.result.current.canRedoNotes).toBe(true);
  });
});
