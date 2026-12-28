import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ClientStatus, RecordingStatus, type Recording, type TranscriptEdit, type TranscriptUtterance } from "@/types";
import { IDLE_RECORDING_POLL_INTERVAL_MS, useRecordingDetail } from "./useRecordingDetail";

// An edit's reply holds the lines it changed, so the page shows them without
// reading the transcript again, and reads it when the reply is not the whole story.
const mocks = vi.hoisted(() => ({
  getRecording: vi.fn(), getRecordingIfChanged: vi.fn(), getTranscript: vi.fn(),
  text: vi.fn(), speaker: vi.fn(), replace: vi.fn(), notify: vi.fn(),
  router: { push: vi.fn(), refresh: vi.fn() },
  navigation: { activePanel: "transcript", chatPanelHeight: 30, setChatPanelHeight: vi.fn(), setActivePanel: vi.fn() },
}));

vi.mock("next/navigation", () => ({ useRouter: () => mocks.router }));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/api")>(),
  getRecording: (...args: unknown[]) => mocks.getRecording(...args),
  getRecordingIfChanged: (...args: unknown[]) => mocks.getRecordingIfChanged(...args),
  getTranscriptUtterances: (...args: unknown[]) => mocks.getTranscript(...args),
  updateTranscriptUtteranceText: (...args: unknown[]) => mocks.text(...args),
  updateTranscriptUtteranceSpeaker: (...args: unknown[]) => mocks.speaker(...args),
  findAndReplace: (...args: unknown[]) => mocks.replace(...args),
  getGlobalSpeakers: async () => [], getSettings: async () => ({}),
}));
vi.mock("@/lib/notificationStore", () => ({ useNotificationStore: () => ({ addNotification: mocks.notify }) }));
vi.mock("@/lib/store", () => ({ useNavigationStore: () => mocks.navigation }));
vi.mock("@/lib/notes/useNoteOutbox", () => ({ useRecordingNotes: () => [] }));
vi.mock("@/lib/notes/useNoteEdits", () => ({ useNoteEdits: () => ({}) }));
vi.mock("@/components/recordings/_hooks/useRecordingActions", () => ({ useRecordingActions: () => ({}) }));
vi.mock("@/components/ViewportDensityProvider", () => ({
  useViewportDensity: () => ({ isCompact: false, isMobile: false }),
}));

const recording = (changeSequence: number): Recording => ({
  id: "rec-1", created_at: "2026-11-01T10:00:00Z", updated_at: "2026-11-01T10:00:00Z",
  name: "Weekly sync", meeting_uid: "meeting-1", status: RecordingStatus.PROCESSED,
  client_status: ClientStatus.IDLE, has_audio: true, has_proxy: true, speakers: [],
  upload_progress: 100, processing_progress: 100, is_archived: false, is_deleted: false,
  transcript: {
    id: 1, created_at: "2026-11-01", updated_at: "2026-11-01", recording_id: "rec-1", segments: [],
    change_sequence: changeSequence,
  },
});
const line = (id: string, text: string, revision = 1, speaker = "SPEAKER_00"): TranscriptUtterance => ({
  id, start: Number(id.slice(1)), end: Number(id.slice(1)) + 1, text, speaker, revision, provisional: false, locked: false,
});
const reply = (
  revision: number, utterances: TranscriptUtterance[], counters: [number, number],
): TranscriptEdit => ({
  recording_id: "rec-1", revision, speakers: [], tombstones: [], utterances,
  previous_change_sequence: counters[0], change_sequence: counters[1],
});

const params = Promise.resolve({ id: "rec-1" });
const advance = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
const mount = async () => {
  const hook = renderHook(() => useRecordingDetail({ params }));
  await advance(0);
  mocks.getTranscript.mockClear();
  return hook;
};
type Hook = Awaited<ReturnType<typeof mount>>;
const lines = ({ result }: Hook) => result.current.transcriptSegments.map((segment) => segment.text);
const edit = ({ result }: Hook, at: number, text: string) =>
  act(() => result.current.handleUpdateSegmentText(result.current.transcriptSegments[at], text));
const nextCheckFinds = async (changeSequence: number) => {
  mocks.getRecordingIfChanged.mockResolvedValueOnce({ recording: recording(changeSequence), etag: `W/"${changeSequence}"` });
  await advance(IDLE_RECORDING_POLL_INTERVAL_MS);
};

describe("the page after an edit's reply", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.spyOn(console, "error").mockImplementation(() => {});
    mocks.getRecording.mockReset().mockResolvedValue(recording(0));
    mocks.getRecordingIfChanged.mockReset().mockResolvedValue(null);
    mocks.getTranscript.mockReset().mockResolvedValue({
      recording_id: "rec-1", revision: 7, speakers: [], tombstones: [],
      utterances: [line("u1", "First"), line("u2", "Second"), line("u3", "Third")],
    });
    for (const mock of [mocks.text, mocks.speaker, mocks.replace, mocks.notify]) mock.mockReset();
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("shows an edit, its undo and its redo without reading the transcript", async () => {
    const hook = await mount();
    mocks.text.mockResolvedValueOnce(reply(8, [line("u2", "Edited", 2)], [0, 1]))
      .mockResolvedValueOnce(reply(9, [line("u2", "Second", 3)], [1, 2]))
      .mockResolvedValueOnce(reply(10, [line("u2", "Edited", 4)], [2, 3]));

    await edit(hook, 1, "Edited");
    expect(lines(hook)).toEqual(["First", "Edited", "Third"]);
    await act(() => hook.result.current.handleUndo());
    expect(lines(hook)).toEqual(["First", "Second", "Third"]);
    expect(hook.result.current.future).toHaveLength(1);
    await act(() => hook.result.current.handleRedo());
    expect(lines(hook)).toEqual(["First", "Edited", "Third"]);
    expect(hook.result.current.history).toHaveLength(1);

    // Each names the line's revision and the transcript's, as the page held them.
    expect(mocks.text.mock.calls).toEqual([
      ["rec-1", "u2", "Edited", 1, 7],
      ["rec-1", "u2", "Second", 2, 8],
      ["rec-1", "u2", "Edited", 3, 9],
    ]);
    // Nor does the next check, which finds the counter the page has taken.
    await nextCheckFinds(3);
    expect(mocks.getTranscript).not.toHaveBeenCalled();
  });

  it("shows Replace All from its reply, and reads the recording for the notes", async () => {
    const hook = await mount();
    mocks.replace.mockResolvedValueOnce(reply(9, [line("u1", "1st", 2), line("u3", "3rd", 2)], [0, 1]));
    mocks.getRecording.mockResolvedValue({
      ...recording(1), transcript: { ...recording(1).transcript!, notes: "Replaced notes" },
    });

    await act(() => hook.result.current.handleGlobalFindAndReplace("ir", "x"));

    expect(lines(hook)).toEqual(["1st", "Second", "3rd"]);
    expect(hook.result.current.recording?.transcript?.notes).toBe("Replaced notes");
    await nextCheckFinds(1);
    expect(mocks.getTranscript).not.toHaveBeenCalled();
  });

  it.each([
    ["a counter that had moved before the edit", "text", [1, 2]],
    ["a speaker change, which can relabel lines around it", "speaker", [0, 2]],
  ] as const)("reads the transcript at the next check after %s", async (_name, kind, counters) => {
    const hook = await mount();
    mocks[kind].mockResolvedValueOnce(
      reply(9, [kind === "text" ? line("u2", "Edited", 2) : line("u2", "Second", 2, "SPEAKER_01")], [...counters]));

    if (kind === "text") await edit(hook, 1, "Edited");
    else {
      await act(() => hook.result.current.handleUpdateSegmentSpeaker(
        hook.result.current.transcriptSegments[1], { name: "Alice Example", scope: "utterance_only" }));
      expect(hook.result.current.transcriptSegments[1].speaker).toBe("SPEAKER_01");
    }
    expect(mocks.getTranscript).not.toHaveBeenCalled();

    await nextCheckFinds(2);
    expect(mocks.getTranscript).toHaveBeenCalledTimes(1);
  });

  it("ends the undo of a speaker change in one full read, however many lines it changed", async () => {
    const hook = await mount();
    const changed = [line("u1", "First", 2, "SPEAKER_01"), line("u2", "Second", 2, "SPEAKER_01")];
    mocks.speaker.mockResolvedValueOnce(reply(9, changed, [0, 1]));
    await act(() => hook.result.current.handleUpdateSegmentSpeaker(
      hook.result.current.transcriptSegments[0], { name: "Alice Example", scope: "speaker_everywhere_in_recording" }));
    mocks.speaker.mockResolvedValue(undefined);
    mocks.getTranscript.mockResolvedValue({
      recording_id: "rec-1", revision: 11, speakers: [], tombstones: [],
      utterances: [line("u1", "First", 3), line("u2", "Second", 3), line("u3", "Third")],
    });

    await act(() => hook.result.current.handleUndo());

    expect(mocks.speaker).toHaveBeenCalledTimes(3);
    expect(mocks.getTranscript.mock.calls).toEqual([["rec-1", undefined]]);
    expect(hook.result.current.transcriptSegments[1].speaker).toBe("SPEAKER_00");
  });

  it.each(["the read after a speaker action", "the page's first read"] as const)(
    "keeps an edit that lands before %s, and reads again for the rest", async (slow) => {
      const held = await mocks.getTranscript();
      let answer!: (lines: typeof held) => void;
      const slowRead = new Promise<typeof held>((resolve) => { answer = resolve; });
      mocks.getRecording.mockResolvedValue({
        ...recording(1), transcript: { ...recording(1).transcript!, has_lines: true, lines_revision: 7 },
      });
      if (slow === "the page's first read") mocks.getTranscript.mockReturnValueOnce(slowRead);
      const hook = await mount();
      if (slow === "the read after a speaker action") mocks.getTranscript.mockReturnValueOnce(slowRead);
      // The panel stores the counter it reads, then waits for the lines.
      let refreshed: Promise<void> | undefined;
      await act(async () => { refreshed = hook.result.current.refreshRecordingView(); await vi.advanceTimersByTimeAsync(0); });
      mocks.text.mockResolvedValueOnce(reply(8, [line("u2", "Edited", 2)], [1, 2]));
      await edit(hook, 1, "Edited");
      expect(lines(hook)).toEqual(["First", "Edited", "Third"]);
      mocks.getTranscript.mockClear().mockResolvedValue({
        ...held, revision: 8, utterances: [line("u1", "First", 1, "SPEAKER_01"), line("u2", "Edited", 2), line("u3", "Third")],
      });

      await act(async () => { answer(held); await refreshed; await vi.advanceTimersByTimeAsync(0); });

      expect(lines(hook)).toEqual(["First", "Edited", "Third"]);
      expect(hook.result.current.transcriptSegments[0].speaker).toBe("SPEAKER_01");
      expect(mocks.getTranscript.mock.calls).toEqual([["rec-1", undefined]]);
    });

  it("takes a lower revision from a read sent after the lines it replaces", async () => {
    const hook = await mount();
    mocks.getTranscript.mockResolvedValue({
      recording_id: "rec-1", revision: 3, speakers: [], tombstones: [], utterances: [line("u9", "Reprocessed")],
    });

    await nextCheckFinds(1);

    expect(lines(hook)).toEqual(["Reprocessed"]);
    expect(mocks.getTranscript).toHaveBeenCalledTimes(1);
  });

  it("reads the whole transcript when the reply counts from an event that is gone, as after a restore", async () => {
    mocks.getTranscript.mockResolvedValue({
      recording_id: "rec-1", revision: 7, revision_at: "2026-11-01T10:00:07", speakers: [], tombstones: [],
      utterances: [line("u1", "First"), line("u2", "Lost")],
    });
    const hook = await mount();
    const after = { ...reply(8, [line("u1", "Edited", 2)], [0, 1]), revision_at: "2026-11-01T11:00:08" };
    const delta = { ...after, after_revision_at: "2026-11-01T11:00:07" };
    mocks.text.mockResolvedValueOnce(delta);
    mocks.getTranscript.mockImplementation(async (_id: string, revision?: number) =>
      revision ? delta : { ...after, utterances: [line("u1", "Edited", 2), line("u2", "Restored")] });

    await edit(hook, 0, "Edited");
    expect(lines(hook)).toEqual(["Edited", "Restored"]);
    expect(mocks.getTranscript.mock.calls).toEqual([["rec-1", 7], ["rec-1", undefined]]);

    // The cursor of that read holds again.
    mocks.text.mockResolvedValueOnce({
      ...reply(9, [line("u1", "Once more", 3)], [1, 2]),
      revision_at: "2026-11-01T11:00:09", after_revision_at: "2026-11-01T11:00:08",
    });
    await edit(hook, 0, "Once more");
    expect(lines(hook)).toEqual(["Once more", "Restored"]);
    expect(mocks.getTranscript).toHaveBeenCalledTimes(2);
  });

  it("reads the transcript when the server answers an edit in full", async () => {
    const hook = await mount();
    mocks.text.mockResolvedValueOnce({ id: 1, segments: [], text: "" });
    mocks.getTranscript.mockResolvedValueOnce(reply(8, [line("u2", "Edited", 2)], [0, 1]));

    await edit(hook, 1, "Edited");

    expect(mocks.getTranscript.mock.calls).toEqual([["rec-1", 7]]);
    expect(lines(hook)).toEqual(["First", "Edited", "Third"]);
  });
});
