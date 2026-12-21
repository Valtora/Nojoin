// @vitest-environment node

import { describe, expect, it } from "vitest";

import { ClientStatus, RecordingStatus, type Recording, type TimelineNote } from "@/types";

import {
  AUDIO_RECHECK_INTERVAL_MS,
  AUDIO_RECHECK_WINDOW_MS,
  hasInFlightTranscriptFeed,
  hasPolledRecordingChanged,
  keepTranscriptCounter,
  noteFilesBeingRead,
  pollFailureMeansRemoved,
  notFoundMeans,
  recordingPollIntervalMs,
  shouldPollRecordingUpdates,
  sideColumnOpeningSize,
} from "./recordingDetailUtils";

const recordingWith = (overrides: Partial<Recording>) =>
  ({
    id: "rec-1",
    name: "Weekly sync",
    status: RecordingStatus.PROCESSED,
    has_proxy: false,
    speakers: [],
    ...overrides,
  }) as unknown as Recording;

describe("polling a recording with no audio and no proxy", () => {
  it("stops the fast proxy poll, since no proxy is coming", () => {
    expect(shouldPollRecordingUpdates(recordingWith({ has_audio: false }))).toBe(
      false,
    );
    expect(shouldPollRecordingUpdates(recordingWith({ has_audio: true }))).toBe(
      true,
    );
  });

  it("still re-checks slowly, so audio a restore moves in later shows up", () => {
    expect(recordingPollIntervalMs(recordingWith({ has_audio: false }))).toBe(
      AUDIO_RECHECK_INTERVAL_MS,
    );
    expect(recordingPollIntervalMs(recordingWith({ has_audio: true }))).toBe(1000);
  });

  it("stops re-checking once the audio has been unavailable for the whole window", () => {
    const missing = recordingWith({ has_audio: false });

    expect(recordingPollIntervalMs(missing, AUDIO_RECHECK_WINDOW_MS - 1)).toBe(
      AUDIO_RECHECK_INTERVAL_MS,
    );
    expect(recordingPollIntervalMs(missing, AUDIO_RECHECK_WINDOW_MS)).toBeNull();
    // The window bounds only the re-check, never the wait for a proxy.
    expect(
      recordingPollIntervalMs(
        recordingWith({ has_audio: true }),
        AUDIO_RECHECK_WINDOW_MS,
      ),
    ).toBe(1000);
  });

  it("does not poll a settled recording that has its audio", () => {
    expect(
      recordingPollIntervalMs(recordingWith({ has_proxy: true, has_audio: true })),
    ).toBeNull();
    // Not checked by the endpoint (null) is not the same as missing.
    expect(
      recordingPollIntervalMs(recordingWith({ has_proxy: true, has_audio: null })),
    ).toBeNull();
  });

  it("treats the arrival of the audio as a change worth re-rendering", () => {
    const before = recordingWith({ has_audio: false });

    expect(hasPolledRecordingChanged(before, { ...before })).toBe(false);
    expect(hasPolledRecordingChanged(before, { ...before, has_audio: true })).toBe(
      true,
    );
  });
});

describe("noticing a change to the live AI notices in a poll", () => {
  const notice = {
    id: "n1", purposes: ["meeting_edge"], provider: "Ollama", model: "fake-500",
    kind: "unavailable", action: "retrying" as const, retry_at: null,
    fixable_by: "you" as const, settings: null, message: "Trying again in 30 seconds.",
  };

  it("takes a notice that appears, changes or leaves, but not a countdown", () => {
    const before = recordingWith({ live_ai_notices: [notice] });
    expect(hasPolledRecordingChanged(before, recordingWith({
      live_ai_notices: [{ ...notice, message: "Trying again in 25 seconds." }],
    }))).toBe(false);
    expect(hasPolledRecordingChanged(before, recordingWith({
      live_ai_notices: [{ ...notice, action: "stopped" }],
    }))).toBe(true);
    expect(hasPolledRecordingChanged(before, recordingWith({ live_ai_notices: [] }))).toBe(true);
  });
});

describe("noticing a change to the speaker cap in a poll", () => {
  it("takes a new cap, which the live Max Speakers field shows", () => {
    const before = recordingWith({ max_speakers: 3 });
    expect(hasPolledRecordingChanged(before, recordingWith({ max_speakers: 3 }))).toBe(false);
    expect(hasPolledRecordingChanged(before, recordingWith({ max_speakers: 4 }))).toBe(true);
    expect(hasPolledRecordingChanged(before, recordingWith({ max_speakers: null }))).toBe(true);
  });
});

describe("noticing a change to the notes in a poll", () => {
  it("refreshes a title or gist produced without a status or transcript change", () => {
    const before = recordingWith({ gist: null });
    expect(hasPolledRecordingChanged(before, { ...before, name: "Launch planning" })).toBe(true);
    expect(hasPolledRecordingChanged(before, { ...before, gist: "Planning the launch." })).toBe(true);
    expect(hasPolledRecordingChanged({ ...before, gist: "Old summary" }, before)).toBe(true);
    const live = { ...before, gist: "Planning the launch.", gist_live: true };
    expect(hasPolledRecordingChanged(live, { ...live, gist_live: false })).toBe(true);
  });

  it("sees a new notes list signature, which the page then fetches the list for", () => {
    const before = recordingWith({ timeline_notes_list_signature: "1:aaaa" });
    expect(
      hasPolledRecordingChanged(before, recordingWith({ timeline_notes_list_signature: "1:aaaa" })),
    ).toBe(false);
    expect(
      hasPolledRecordingChanged(before, recordingWith({ timeline_notes_list_signature: "1:bbbb" })),
    ).toBe(true);
    expect(
      hasPolledRecordingChanged(before, recordingWith({ timeline_notes_list_signature: "0:cccc" })),
    ).toBe(true);
  });

  it("ignores the live audio clock, which moves on every poll", () => {
    const before = recordingWith({ live_audio_ms: 1_000 });
    expect(
      hasPolledRecordingChanged(before, { ...before, live_audio_ms: 2_000 }),
    ).toBe(false);
  });
});

describe("notFoundMeans", () => {
  const ALICE = { id: 1, username: "alice" };
  const BOB = { id: 2, username: "bob" };
  const notHeld = () => false;

  it("reads a 404 as a removal when the account that loaded the recording is still signed in", async () => {
    await expect(notFoundMeans(1, async () => ALICE, notHeld)).resolves.toEqual({ kind: "removed" });
  });

  it("names the account the server answered with when it is another", async () => {
    await expect(notFoundMeans(1, async () => BOB, notHeld)).resolves.toEqual({
      kind: "signed-in-elsewhere",
      username: "bob",
    });
  });

  it("says nothing more while sign-in is held, as its dialog has opened", async () => {
    await expect(notFoundMeans(1, async () => BOB, () => true)).resolves.toBeNull();
  });

  it("reads whether sign-in is held only once the server has answered", async () => {
    let held = false;
    const answer = notFoundMeans(
      1,
      async () => {
        // The answer is what holds it: a held page's `/users/me` opens the dialog.
        held = true;
        return BOB;
      },
      () => held,
    );
    await expect(answer).resolves.toBeNull();
  });

  it("does nothing when it can't tell who is signed in", async () => {
    await expect(
      notFoundMeans(1, async () => Promise.reject(new Error("Network Error")), notHeld),
    ).resolves.toBeNull();
  });

  it("claims no removal when the page never learnt which account loaded it", async () => {
    await expect(notFoundMeans(null, async () => BOB, notHeld)).resolves.toBeNull();
  });
});

describe("pollFailureMeansRemoved", () => {
  it("accepts the publication marker transition even when processing metadata is unchanged", () => {
    const before = recordingWith({ status: RecordingStatus.PROCESSING, previous_publication_available: true });
    expect(hasPolledRecordingChanged(before, { ...before, previous_publication_available: false })).toBe(true);
    expect(hasPolledRecordingChanged(before, { ...before })).toBe(false);
  });

  it("reads a 404 as a removed recording while the session works", () => {
    expect(pollFailureMeansRemoved(404, true)).toBe(true);
  });

  it("ignores a 404 while the session belongs to someone else", () => {
    // Another tab signed in as a different account: the recording still exists.
    expect(pollFailureMeansRemoved(404, false)).toBe(false);
  });

  it("ignores other failures", () => {
    expect(pollFailureMeansRemoved(401, true)).toBe(false);
    expect(pollFailureMeansRemoved(null, true)).toBe(false);
  });
});

describe("polling while a note's file is read", () => {
  const withFile = (status: string, useInNotes: boolean) =>
    [{ id: "n1", attachment: { status, use_in_notes: useInNotes } }] as unknown as TimelineNote[];

  it("reads the recording again until a file switched on has been read", () => {
    const processed = recordingWith({ has_audio: true, has_proxy: true });
    expect(recordingPollIntervalMs(processed)).toBeNull();

    expect(noteFilesBeingRead(withFile("PROCESSING", true))).toBe(true);
    expect(noteFilesBeingRead(withFile("PENDING", false))).toBe(false);
    expect(noteFilesBeingRead(withFile("READY", true))).toBe(false);
    expect(noteFilesBeingRead(null)).toBe(false);
    expect(recordingPollIntervalMs(processed, 0, true)).toBe(3000);
  });

  it("does not wait for an image that is read only once the recording stops", () => {
    const [waiting] = withFile("PENDING", true);
    expect(noteFilesBeingRead([waiting])).toBe(true);
    waiting.attachment!.awaits_stop = true;
    expect(noteFilesBeingRead([waiting])).toBe(false);
  });
});

describe("which in-flight recordings have live lines to read (#835)", () => {
  const withTranscript = (transcript_status: string | null, overrides: Partial<Recording> = {}) => recordingWith({
    status: RecordingStatus.QUEUED, client_status: ClientStatus.IDLE,
    transcript: transcript_status === null ? undefined
      : { id: 1, recording_id: "rec-1", created_at: "", updated_at: "", segments: [], transcript_status },
    ...overrides,
  });

  it("is true for a capture, recording, paused or stopped", () => {
    expect(hasInFlightTranscriptFeed(withTranscript(null, {
      status: RecordingStatus.UPLOADING, client_status: ClientStatus.RECORDING,
    }))).toBe(true);
    expect(hasInFlightTranscriptFeed(withTranscript(null, { status: RecordingStatus.PAUSED }))).toBe(true);
    expect(hasInFlightTranscriptFeed(withTranscript("processing"))).toBe(true);
  });

  it("is true for a finished transcript a later step runs over", () => {
    expect(hasInFlightTranscriptFeed(withTranscript("completed", { status: RecordingStatus.PROCESSING }))).toBe(true);
  });

  it("is false for an import or a reprocess before it publishes", () => {
    expect(hasInFlightTranscriptFeed(withTranscript(null, {
      status: RecordingStatus.UPLOADING, client_status: undefined,
    }))).toBe(false);
    expect(hasInFlightTranscriptFeed(withTranscript(null))).toBe(false);
    expect(hasInFlightTranscriptFeed(withTranscript("pending"))).toBe(false);
    expect(hasInFlightTranscriptFeed(withTranscript("error"))).toBe(false);
  });

  // The retry resets the transcript to pending, and keeps the lines (#1274).
  const retryKeepingLines = (status: RecordingStatus) => {
    const recording = withTranscript("pending", { status });
    return { ...recording, transcript: { ...recording.transcript!, retry_keeps_lines: true } };
  };

  it("is true while a retry keeps the live lines of a first pass that failed", () => {
    expect(hasInFlightTranscriptFeed(retryKeepingLines(RecordingStatus.QUEUED))).toBe(true);
    expect(hasInFlightTranscriptFeed(retryKeepingLines(RecordingStatus.PROCESSING))).toBe(true);
  });

  it("notices the transcript's status move on a poll", () => {
    expect(hasPolledRecordingChanged(withTranscript("pending"), withTranscript("completed"))).toBe(true);
    expect(hasPolledRecordingChanged(
      withTranscript("pending"), retryKeepingLines(RecordingStatus.QUEUED),
    )).toBe(true);
  });
});

describe("sideColumnOpeningSize", () => {
  it("keeps the density's share where it is already wide enough", () => {
    expect(sideColumnOpeningSize(1_600, true)).toBe(22);
    expect(sideColumnOpeningSize(1_600, false)).toBe(25);
  });

  // A 1440 px window less the nav and the recordings list leaves about 900 px,
  // where 22% left the column about 200 px wide (#841).
  it("opens a narrow page's column 20rem wide", () => {
    expect(sideColumnOpeningSize(1_100, true)).toBe(30);
    expect((1_100 * 30) / 100).toBeGreaterThanOrEqual(320);
  });

  it("never gives the column more than 35% of the page", () => {
    expect(sideColumnOpeningSize(912, true)).toBe(35);
    expect(sideColumnOpeningSize(700, false)).toBe(35);
  });

  it("falls back to the share before the page is measured", () => {
    expect(sideColumnOpeningSize(0, true)).toBe(22);
    expect(sideColumnOpeningSize(Number.NaN, false)).toBe(25);
  });
});

describe("keeping the page's transcript change counter", () => {
  const withCounter = (changeSequence: number | undefined, overrides: Partial<Recording> = {}) =>
    recordingWith({ transcript: { change_sequence: changeSequence, notes: "Read" } as Recording["transcript"], ...overrides });

  it("keeps the counter the page has caught up with, and the rest of the read", () => {
    const kept = keepTranscriptCounter(withCounter(4, { name: "Renamed" }), withCounter(2));
    expect(kept.transcript?.change_sequence).toBe(2);
    expect(kept.transcript?.notes).toBe("Read");
    expect(kept.name).toBe("Renamed");
  });

  it("keeps a missing counter, so the next check loads the transcript", () => {
    expect(keepTranscriptCounter(withCounter(1), recordingWith({}))
      .transcript?.change_sequence).toBeUndefined();
  });

  it("returns the read as it is when the counter has not moved, the recording differs or nothing is shown", () => {
    const read = withCounter(3);
    expect(keepTranscriptCounter(read, withCounter(3))).toBe(read);
    expect(keepTranscriptCounter(read, withCounter(1, { id: "rec-2" }))).toBe(read);
    expect(keepTranscriptCounter(read, null)).toBe(read);
  });
});

describe("noticing a long meeting's notes move to their next step in a poll", () => {
  it("takes the new step, which the notes tab shows", () => {
    const step = (notes_progress: string | null) =>
      recordingWith({ transcript: { notes_status: "generating", notes_progress } as Recording["transcript"] });
    const before = step("Drafting notes, part 2 of 5");
    expect(hasPolledRecordingChanged(before, step("Drafting notes, part 2 of 5"))).toBe(false);
    expect(hasPolledRecordingChanged(before, step("Drafting notes, part 3 of 5"))).toBe(true);
    expect(hasPolledRecordingChanged(before, step(null))).toBe(true);
  });
});
