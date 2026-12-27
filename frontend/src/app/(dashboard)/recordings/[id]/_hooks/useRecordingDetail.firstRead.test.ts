import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { rememberRecordingEtag } from "@/lib/api/recordingEtags";
import {
  ClientStatus, RecordingStatus, type Recording, type RecordingSpeaker, type TranscriptUtteranceList,
} from "@/types";
import { IDLE_RECORDING_POLL_INTERVAL_MS, useRecordingDetail } from "./useRecordingDetail";

const mocks = vi.hoisted(() => ({
  getRecording: vi.fn(), getRecordingIfChanged: vi.fn(), getTranscript: vi.fn(),
  router: { push: vi.fn(), refresh: vi.fn() },
  navigation: { activePanel: "transcript", chatPanelHeight: 30, setChatPanelHeight: vi.fn(), setActivePanel: vi.fn() },
  notes: [],
}));

vi.mock("next/navigation", () => ({ useRouter: () => mocks.router }));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/api")>(),
  getRecording: (...args: unknown[]) => mocks.getRecording(...args),
  getRecordingIfChanged: (...args: unknown[]) => mocks.getRecordingIfChanged(...args),
  getTranscriptUtterances: (...args: unknown[]) => mocks.getTranscript(...args),
  getGlobalSpeakers: async () => [], getSpeakerCandidates: async () => [], getSettings: async () => ({}),
}));
vi.mock("@/lib/store", () => ({ useNavigationStore: () => mocks.navigation }));
vi.mock("@/lib/notes/useNoteOutbox", () => ({ useRecordingNotes: () => mocks.notes }));
vi.mock("@/lib/notes/useNoteEdits", () => ({ useNoteEdits: () => ({}) }));
vi.mock("@/components/recordings/_hooks/useRecordingActions", () => ({ useRecordingActions: () => ({}) }));
vi.mock("@/components/ViewportDensityProvider", () => ({
  useViewportDensity: () => ({ isCompact: false, isMobile: false }),
}));

const speaker = (id: number, name: string) => ({ id, name, diarization_label: `SPEAKER_0${id}` }) as RecordingSpeaker;
const ALICE = speaker(1, "Alice Example");
const BOB = speaker(2, "Bob Example");

const recording = (overrides: Partial<Recording> = {}): Recording => ({
  id: "rec-1", created_at: "2026-10-27T10:00:00Z", updated_at: "2026-10-27T10:00:00Z",
  name: "Meeting", meeting_uid: "meeting-1", status: RecordingStatus.PROCESSED,
  client_status: ClientStatus.IDLE, has_audio: true, has_proxy: true, speakers: [ALICE, BOB],
  upload_progress: 100, processing_progress: 100, is_archived: false, is_deleted: false,
  transcript: { has_lines: true, lines_revision: 4, segments: [], text: "" } as unknown as Recording["transcript"],
  ...overrides,
});

const transcript = (text: string, overrides: Partial<TranscriptUtteranceList> = {}): TranscriptUtteranceList => ({
  recording_id: "rec-1", revision: 4, speakers: [BOB, ALICE], tombstones: [],
  utterances: [{ id: "line", start: 0, end: 1, text, speaker: "SPEAKER_01", revision: 1 }],
  ...overrides,
});

const params = Promise.resolve({ id: "rec-1" });
const advance = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
const mount = () => renderHook(() => useRecordingDetail({ params }));

describe("opening a recording", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    mocks.getRecording.mockReset().mockResolvedValue(recording());
    mocks.getRecordingIfChanged.mockReset().mockResolvedValue(null);
    mocks.getTranscript.mockReset().mockResolvedValue(transcript("First words"));
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("reads the transcript beside the recording, once", async () => {
    let answer: (read: Recording) => void = () => {};
    mocks.getRecording.mockReturnValue(new Promise((resolve) => { answer = resolve; }));
    const { result } = mount();
    await advance(0);
    expect(mocks.getTranscript).toHaveBeenCalledTimes(1);

    answer(recording());
    await advance(0);

    expect(result.current.transcriptSegments.map((line) => line.text)).toEqual(["First words"]);
    expect(result.current.transcriptLoading).toBe(false);
    expect(mocks.getTranscript).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["an earlier revision", { revision: 3 }],
    ["a speaker since renamed", { speakers: [speaker(1, "Speaker 1"), BOB] }],
  ])("reads it again when the early answer has %s", async (_, stale) => {
    mocks.getTranscript.mockReset()
      .mockResolvedValueOnce(transcript("Older words", stale))
      .mockResolvedValue(transcript("Newer words"));
    const { result } = mount();
    await advance(0);

    expect(result.current.transcriptSegments.map((line) => line.text)).toEqual(["Newer words"]);
    expect(mocks.getTranscript).toHaveBeenCalledTimes(2);
  });

  it("ends the early read of a recording in progress", async () => {
    mocks.getRecording.mockResolvedValue(recording({ status: RecordingStatus.PROCESSING, transcript: undefined }));
    mocks.getTranscript.mockReset().mockReturnValue(new Promise(() => {}));
    mount();
    await advance(0);

    const signal = mocks.getTranscript.mock.calls[0][2] as AbortSignal;
    expect(signal.aborted).toBe(true);
  });

  it("checks the idle page with the ETag it opened with", async () => {
    const read = recording();
    rememberRecordingEtag(read, 'W/"PROCESSED-0"');
    mocks.getRecording.mockResolvedValue(read);
    mount();
    await advance(0);
    await advance(IDLE_RECORDING_POLL_INTERVAL_MS);

    expect(mocks.getRecordingIfChanged).toHaveBeenLastCalledWith("rec-1", 'W/"PROCESSED-0"');
  });

  it("says the transcript is loading and keeps trying when it cannot be read", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    mocks.getTranscript.mockReset().mockRejectedValue(new Error("offline"));
    const { result } = mount();
    await advance(0);
    expect(result.current.transcriptLoading).toBe(true);
    await advance(3_000);
    expect(result.current.transcriptLoading).toBe(true);

    mocks.getTranscript.mockResolvedValue(transcript("First words"));
    await advance(3_000);
    expect(result.current.transcriptSegments.map((line) => line.text)).toEqual(["First words"]);
    expect(result.current.transcriptLoading).toBe(false);

    const reads = mocks.getTranscript.mock.calls.length;
    await advance(9_000);
    expect(mocks.getTranscript).toHaveBeenCalledTimes(reads);
  });
});
