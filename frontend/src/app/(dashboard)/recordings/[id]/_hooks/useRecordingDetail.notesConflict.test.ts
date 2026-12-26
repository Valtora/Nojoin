import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { NotificationAction } from "@/lib/notificationStore";
import {
  ClientStatus, RecordingStatus, type Recording, type TimelineNote, type TranscriptUtteranceList,
} from "@/types";
import { IDLE_RECORDING_POLL_INTERVAL_MS, useRecordingDetail } from "./useRecordingDetail";
import { NOTES_RETRY_MS } from "./useWaitingNotesSave";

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
const mount = async () => {
  const hook = renderHook(() => useRecordingDetail({ params }));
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
const busy = () => Object.assign(new Error("busy"), {
  response: { status: 409, data: { detail: { code: "notes_busy", message: "Notes are being generated." } } },
});
const generating = () => {
  const running = recording(1);
  running.transcript!.notes_status = "generating";
  return running;
};
/** Whether the page asks before it is closed. */
const asksBeforeLeaving = () =>
  !window.dispatchEvent(new Event("beforeunload", { cancelable: true }));
const lastNotice = () => mocks.notify.mock.lastCall?.[0];
const conflictActions = (): NotificationAction[] => {
  const call = mocks.notify.mock.calls.find(([payload]) => payload.persistent);
  return call?.[0].actions ?? [];
};

describe("saving notes someone else may also be editing", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.spyOn(console, "error").mockImplementation(() => {});
    mocks.getRecording.mockReset().mockResolvedValue(recording(0));
    mocks.getRecordingIfChanged.mockReset().mockResolvedValue(null);
    mocks.getTranscript.mockReset().mockResolvedValue(utterances("Original", 1));
    mocks.updateNotes.mockReset();
    mocks.notify.mockReset();
    mocks.dismissToast.mockReset();
    mocks.notes = [];
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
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

  it("offers their version or mine when someone else saved first", async () => {
    mocks.updateNotes
      .mockRejectedValueOnce(conflict("Bob's notes", "rev-bob"))
      .mockResolvedValueOnce({ notes: "Mine", notes_revision: "rev-mine", status: "ok" });
    const hook = await mount();

    await act(async () => { await hook.result.current.handleNotesChange("Mine"); });

    const actions = conflictActions();
    expect(actions.map((action) => action.label)).toEqual(["Show their version", "Keep mine"]);
    expect(mocks.notify).toHaveBeenCalledTimes(1);

    await act(async () => {
      actions[1].onClick();
      await vi.advanceTimersByTimeAsync(0);
    });
    // Keeping mine saves it again, now over the version it was shown.
    expect(mocks.updateNotes).toHaveBeenLastCalledWith("rec-1", "Mine", "rev-bob");
  });

  it.each([
    ["what was typed on since, in the same text", "rev-a", "Mine and more"],
    ["the refused text, not what was typed into the other version", "rev-bob", "Mine"],
  ])("keeps as mine %s", async (_, base, mine) => {
    mocks.updateNotes.mockRejectedValue(conflict("Bob's notes", "rev-bob"));
    const hook = await mount();
    await act(async () => { await hook.result.current.handleNotesChange("Mine", () => "rev-a"); });
    const [, keepMine] = conflictActions();
    await act(async () => { await hook.result.current.handleNotesChange("Mine and more", () => base); });

    await act(async () => {
      keepMine.onClick();
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(mocks.updateNotes).toHaveBeenLastCalledWith("rec-1", mine, "rev-bob");
  });

  it("loads the other version when the user chooses it", async () => {
    mocks.updateNotes.mockRejectedValueOnce(conflict("Bob's notes", "rev-bob"));
    const hook = await mount();
    await act(async () => { await hook.result.current.handleNotesChange("Mine"); });
    mocks.getRecording.mockResolvedValue({
      ...recording(1),
      transcript: { ...recording(1).transcript!, notes: "Bob's notes", notes_revision: "rev-bob" },
    });

    await act(async () => {
      conflictActions()[0].onClick();
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(hook.result.current.recording?.transcript?.notes).toBe("Bob's notes");
    expect(mocks.updateNotes).toHaveBeenCalledTimes(1);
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

    await act(async () => { await hook.result.current.handleNotesUndo(); });

    // Putting back the text from before "Mine" would drop Bob's edit, so the
    // undo is checked against rev-mine and refused, with the usual choices.
    expect(mocks.updateNotes).toHaveBeenLastCalledWith(
      "rec-1", "Alice Example will send the plan.", "rev-mine",
    );
    expect(conflictActions().map((action) => action.label)).toEqual(["Show their version", "Keep mine"]);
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
    await act(async () => { await hook.result.current.handleNotesRedo(); });

    expect(mocks.updateNotes).toHaveBeenLastCalledWith("rec-1", "Mine", "rev-undone");
    expect(conflictActions().map((action) => action.label)).toEqual(["Show their version", "Keep mine"]);
  });

  it("keeps a save made while the notes are being generated, and sends it once they are", async () => {
    mocks.updateNotes.mockRejectedValue(busy());
    // Somebody else started the run, so this page has not heard of it yet.
    const hook = await mount();
    mocks.getRecording.mockResolvedValue(generating());

    await act(async () => { await hook.result.current.handleNotesChange("One"); });
    await act(async () => { await hook.result.current.handleNotesChange("One and two"); });

    expect(conflictActions().map((action) => action.label)).toEqual(["Try again"]);
    expect(mocks.updateNotes).toHaveBeenCalledTimes(2);

    mocks.updateNotes.mockReset().mockRejectedValue(conflict("Generated notes", "rev-new"));
    mocks.notify.mockReset();
    mocks.getRecording.mockResolvedValue(withNotes(2, "Generated notes", "rev-new"));
    await advance(IDLE_RECORDING_POLL_INTERVAL_MS);

    // The latest text only, from the notes it was typed into. The run wrote
    // new ones, so the user picks between the two.
    expect(mocks.updateNotes.mock.calls).toEqual([["rec-1", "One and two", "rev-a"]]);
    expect(mocks.dismissToast).toHaveBeenCalledWith("notes-save-waiting");
    expect(conflictActions().map((action) => action.label)).toEqual(["Show the new notes", "Keep mine"]);
  });

  it("keeps the text that waits when Undo is asked for, and says when a run refuses one", async () => {
    mocks.updateNotes.mockRejectedValue(busy());
    const hook = await mount();
    mocks.getRecording.mockResolvedValue(generating());
    await act(async () => { await hook.result.current.handleNotesChange("Mine"); });

    await act(async () => { await hook.result.current.handleNotesUndo(); });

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
    await act(async () => { await hook.result.current.handleNotesUndo(); });
    expect(lastNotice()).toEqual({ type: "error", message: "Notes are being generated." });
    await advance(NOTES_RETRY_MS);
    expect(mocks.updateNotes).toHaveBeenCalledTimes(1);
    expect(hook.result.current.canUndoNotes).toBe(true);
  });

  it("tells the editor when a newer save takes the place of one that waits", async () => {
    mocks.updateNotes.mockRejectedValue(busy());
    const hook = await mount();
    const replaced = vi.fn();
    await act(async () => {
      const outcome = await hook.result.current.handleNotesChange("One");
      if (outcome.status === "waiting") void outcome.resolution.then(replaced);
    });
    await act(async () => { await hook.result.current.handleNotesChange("One and two"); });

    expect(replaced).toHaveBeenCalledWith({ status: "superseded" });
  });

  it.each([
    ["ended before the page looked", () => Promise.resolve(recording(1))],
    ["could not be read", () => Promise.reject(new Error("offline"))],
  ])("sends the text again by itself when the run %s", async (_, read) => {
    mocks.updateNotes.mockRejectedValueOnce(busy());
    const hook = await mount();
    mocks.getRecording.mockImplementation(read);
    await act(async () => { await hook.result.current.handleNotesChange("Mine"); });
    mocks.updateNotes.mockResolvedValue({ notes: "Mine", notes_revision: "rev-b", status: "ok" });

    await advance(NOTES_RETRY_MS);

    expect(mocks.updateNotes).toHaveBeenCalledTimes(2);
    expect(mocks.dismissToast).toHaveBeenCalledWith("notes-save-waiting");
    expect(asksBeforeLeaving()).toBe(false);
  });

  it("goes on waiting when the server fails, until the text is saved", async () => {
    mocks.updateNotes.mockRejectedValueOnce(busy());
    const hook = await mount();
    await act(async () => { await hook.result.current.handleNotesChange("Mine"); });
    mocks.updateNotes.mockRejectedValue(new Error("Request failed with status code 500"));

    await advance(NOTES_RETRY_MS);
    expect(mocks.updateNotes).toHaveBeenCalledTimes(2);
    expect(lastNotice()).toMatchObject({ id: "notes-save-waiting", persistent: true });
    expect(lastNotice().message).toMatch(/server could not save it/);
    expect(asksBeforeLeaving()).toBe(true);

    // What was typed since goes with it.
    await act(async () => { await hook.result.current.handleNotesChange("Mine and more"); });
    expect(asksBeforeLeaving()).toBe(true);
    mocks.updateNotes.mockReset().mockResolvedValue({ notes: "", notes_revision: "rev-b", status: "ok" });
    await advance(4 * NOTES_RETRY_MS);
    expect(mocks.updateNotes.mock.calls).toEqual([["rec-1", "Mine and more", "rev-a"]]);
    expect(asksBeforeLeaving()).toBe(false);
  });

  it("says the text was not saved when the user had left before the refusal", async () => {
    const hook = await mount();
    let refuse: (error: Error) => void = () => undefined;
    mocks.updateNotes.mockImplementation(() => new Promise((_, reject) => { refuse = reject; }));
    void hook.result.current.handleNotesChange("Mine");
    await advance(0);
    hook.unmount();

    refuse(busy());
    await advance(10 * NOTES_RETRY_MS);

    expect(mocks.updateNotes).toHaveBeenCalledTimes(1);
    expect(mocks.notify).toHaveBeenCalledTimes(1);
    expect(lastNotice().message).toMatch(/was not saved/);
    expect(lastNotice().actions.map(({ label }: NotificationAction) => label)).toEqual(["Copy the notes"]);
  });
});
