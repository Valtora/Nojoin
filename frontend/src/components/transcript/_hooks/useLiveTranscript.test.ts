import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  LIVE_TRANSCRIPT_FULL_READ_INTERVAL_MS,
  LIVE_TRANSCRIPT_HIDDEN_POLL_INTERVAL_MS,
  LIVE_TRANSCRIPT_POLL_INTERVAL_MS,
  LIVE_TRANSCRIPT_READ_TIMEOUT_MS,
  LIVE_TRANSCRIPT_RELABEL_READ_INTERVAL_MS,
  LIVE_TRANSCRIPT_RETRY_MAX_MS,
  LIVE_TRANSCRIPT_RETRY_MS,
  useLiveTranscript,
} from "./useLiveTranscript";
import { lineIsSettling } from "@/lib/transcript/settling";
import { ClientStatus, Recording, RecordingStatus } from "@/types";

const getTranscriptUtterances = vi.fn();

vi.mock("@/lib/api/transcript", () => ({
  getTranscriptUtterances: (...args: unknown[]) =>
    getTranscriptUtterances(...args),
}));

const buildRecording = (overrides: Partial<Recording> = {}): Recording => ({
  id: "rec-1",
  created_at: "2026-07-25T10:00:00Z",
  updated_at: "2026-07-25T10:00:00Z",
  name: "Live meeting",
  meeting_uid: "meeting-1",
  status: RecordingStatus.UPLOADING,
  client_status: ClientStatus.RECORDING,
  upload_progress: 10,
  processing_progress: 0,
  is_archived: false,
  is_deleted: false,
  ...overrides,
});

const buildUtterance = (
  id: string,
  start: number,
  text: string,
  revision: number,
) => ({
  id,
  start,
  end: start + 1,
  start_ms: start * 1000,
  end_ms: (start + 1) * 1000,
  text,
  speaker: "UNKNOWN",
  state: "provisional",
  revision,
  provisional: true,
  segment_source: "live",
});

const buildDelta = (
  revision: number,
  utterances: ReturnType<typeof buildUtterance>[],
) => ({
  recording_id: "rec-1",
  revision,
  utterances,
  tombstones: [],
  speakers: [],
});

/**
 * Settle pending promises without moving the clock.
 *
 * Testing Library's waitFor advances fake timers itself, which would fire extra
 * poll ticks and make the call sequence untestable. Drive the clock explicitly
 * instead so each assertion sees exactly the polls it asked for.
 */
const flushPendingRequests = () =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(0);
  });

const advance = (ms: number) =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });

const advanceOnePoll = () => advance(LIVE_TRANSCRIPT_POLL_INTERVAL_MS);

/** The revision each read asked from, `undefined` for a read of the whole transcript. */
const askedFrom = () => getTranscriptUtterances.mock.calls.map((call) => call[1] as number | undefined);

const setTabHidden = (hidden: boolean) => {
  vi.spyOn(document, "visibilityState", "get").mockReturnValue(hidden ? "hidden" : "visible");
  act(() => { document.dispatchEvent(new Event("visibilitychange")); });
};

describe("useLiveTranscript", () => {
  it("coalesces action refreshes behind the current read and then reads what they changed", async () => {
    let answer!: (value: ReturnType<typeof buildDelta>) => void;
    getTranscriptUtterances.mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }))
      .mockResolvedValueOnce({ ...buildDelta(8, [buildUtterance("new", 0, "After split", 8)]), tombstones: ["old"] });
    const { result } = renderHook(() => useLiveTranscript(buildRecording()));
    act(() => { result.current.refresh(); result.current.refresh(); });
    expect(getTranscriptUtterances).toHaveBeenCalledTimes(1);
    await act(async () => answer(buildDelta(4, [buildUtterance("old", 0, "Before split", 4)])));
    await flushPendingRequests();
    expect(getTranscriptUtterances).toHaveBeenCalledTimes(2);
    // The changes committed before they were answered, so a delta holds them.
    expect(getTranscriptUtterances.mock.calls[1][1]).toBe(4);
    expect(result.current.segments.map((segment) => segment.id)).toEqual(["new"]);
  });
  beforeEach(() => {
    vi.useFakeTimers();
    getTranscriptUtterances.mockReset();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("does not poll for settled recordings", () => {
    renderHook(() =>
      useLiveTranscript(
        buildRecording({
          status: RecordingStatus.PROCESSED,
          client_status: undefined,
        }),
      ),
    );

    expect(getTranscriptUtterances).not.toHaveBeenCalled();
  });

  it("loads the transcript so far, then polls for deltas from that revision", async () => {
    getTranscriptUtterances
      .mockResolvedValueOnce(
        buildDelta(4, [buildUtterance("a", 0, "first line", 4)]),
      )
      .mockResolvedValueOnce(
        buildDelta(7, [buildUtterance("b", 5, "second line", 7)]),
      );

    const { result } = renderHook(() => useLiveTranscript(buildRecording()));

    await flushPendingRequests();
    expect(result.current.hasLoaded).toBe(true);
    expect(getTranscriptUtterances).toHaveBeenCalledWith("rec-1", undefined, expect.any(AbortSignal));
    expect(result.current.segments.map((segment) => segment.text)).toEqual([
      "first line",
    ]);

    await advanceOnePoll();

    // The cursor advances so each poll asks only for what it has not seen.
    expect(getTranscriptUtterances).toHaveBeenLastCalledWith("rec-1", 4, expect.any(AbortSignal));
    expect(result.current.segments.map((segment) => segment.text)).toEqual([
      "first line",
      "second line",
    ]);
  });

  it("keeps the transcript and keeps polling when a request fails", async () => {
    const consoleError = vi
      .spyOn(console, "error")
      .mockImplementation(() => undefined);

    getTranscriptUtterances
      .mockResolvedValueOnce(
        buildDelta(2, [buildUtterance("a", 0, "survives", 2)]),
      )
      .mockRejectedValueOnce(new Error("network blip"))
      .mockResolvedValueOnce(buildDelta(5, [buildUtterance("b", 5, "recovered", 5)]));

    const { result } = renderHook(() => useLiveTranscript(buildRecording()));
    await flushPendingRequests();

    await advanceOnePoll();

    // A transient failure must not blank the panel over a running meeting.
    expect(result.current.segments.map((segment) => segment.text)).toEqual([
      "survives",
    ]);
    expect(consoleError).toHaveBeenCalled();

    await advance(LIVE_TRANSCRIPT_RETRY_MS);

    expect(result.current.segments.map((segment) => segment.text)).toEqual([
      "survives",
      "recovered",
    ]);
    expect(askedFrom()).toEqual([undefined, 2, 2]);
  });

  it("leaves a failing server alone for longer each time, then goes on from the lines it holds", async () => {
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    getTranscriptUtterances.mockResolvedValueOnce(buildDelta(2, [buildUtterance("a", 0, "first line", 2)]));
    const { result } = renderHook(() => useLiveTranscript(buildRecording()));
    await flushPendingRequests();

    getTranscriptUtterances.mockReset();
    getTranscriptUtterances.mockRejectedValue(new Error("502"));
    const failedAt: number[] = [];
    for (let second = 1; second <= 60; second += 1) {
      const before = getTranscriptUtterances.mock.calls.length;
      await advance(1000);
      if (getTranscriptUtterances.mock.calls.length > before) failedAt.push(second);
    }
    expect(failedAt).toEqual([1, 3, 7, 15, 31, 47]);

    getTranscriptUtterances.mockReset();
    getTranscriptUtterances.mockImplementation(async (_id: string, afterRevision?: number) =>
      buildDelta(3, afterRevision === 2 ? [buildUtterance("b", 5, "back again", 3)] : []));
    await advance(LIVE_TRANSCRIPT_RETRY_MAX_MS);
    expect(result.current.segments.map((segment) => segment.text)).toEqual(["first line", "back again"]);
    const since = getTranscriptUtterances.mock.calls.length;
    await advance(5 * LIVE_TRANSCRIPT_POLL_INTERVAL_MS);
    expect(askedFrom().slice(since)).toEqual([3, 3, 3, 3, 3]);
  });

  it.each([
    ["the 15-minute one, tried once", false, 1],
    ["one for held lines that changed, tried less and less often", true, 5],
  ])("keeps the text coming from a server that cannot finish a whole read: %s", async (_case, settling, tries) => {
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    let revision = 4;
    getTranscriptUtterances
      .mockResolvedValueOnce(buildDelta(4, [buildUtterance("a", 0, "first line", 4)]))
      .mockImplementation((_id: string, afterRevision?: number) => {
        if (afterRevision === undefined) return new Promise(() => {});
        revision += 1;
        return Promise.resolve({
          ...buildDelta(revision, [buildUtterance("newest", 5, `text ${revision}`, revision)]), settling_required: settling,
        });
      });
    const { result } = renderHook(() => useLiveTranscript(buildRecording()));
    await flushPendingRequests();
    await advance(LIVE_TRANSCRIPT_FULL_READ_INTERVAL_MS + LIVE_TRANSCRIPT_READ_TIMEOUT_MS + LIVE_TRANSCRIPT_RETRY_MS);
    await advance(10 * 60_000);

    expect(askedFrom().filter((from) => from === undefined)).toHaveLength(1 + tries);
    expect(result.current.segments.map((segment) => segment.text)).toEqual(["first line", `text ${revision}`]);
    // Each try held the text up for its 15 seconds and the rest after it.
    expect(revision).toBeGreaterThan(4 + 25 * 60 - tries * 18);
  });

  it("gives a slow server a rest as long as its answer, and asks it one thing at a time", async () => {
    const began = Date.now();
    const askedAt: number[] = [];
    getTranscriptUtterances.mockImplementation(() => {
      askedAt.push((Date.now() - began) / 1000);
      return new Promise((resolve) => {
        setTimeout(() => resolve(buildDelta(4, [])), 4000);
      });
    });
    const { result } = renderHook(() => useLiveTranscript(buildRecording()));
    await advance(9000);
    act(() => result.current.refresh());
    act(() => result.current.refresh());
    await advance(20_000);

    // The one at 12 s follows the refreshes, straight after the read they found running.
    expect(askedAt).toEqual([0, 8, 12, 20, 28]);
  });

  it("asks less often while the tab is hidden, and at once when it is shown again", async () => {
    getTranscriptUtterances.mockResolvedValue(buildDelta(4, []));
    renderHook(() => useLiveTranscript(buildRecording()));
    await flushPendingRequests();
    const readsIn = async (ms: number) => {
      const before = getTranscriptUtterances.mock.calls.length;
      await advance(ms);
      return getTranscriptUtterances.mock.calls.length - before;
    };
    expect(await readsIn(30_000)).toBe(30_000 / LIVE_TRANSCRIPT_POLL_INTERVAL_MS);

    setTabHidden(true);
    expect(await readsIn(30_000)).toBe(30_000 / LIVE_TRANSCRIPT_HIDDEN_POLL_INTERVAL_MS);

    expect(await readsIn(LIVE_TRANSCRIPT_POLL_INTERVAL_MS)).toBe(0);
    setTabHidden(false);
    expect(await readsIn(0)).toBe(1);
    // Flicking between tabs asks for nothing more.
    for (const hidden of [true, false, true, false]) setTabHidden(hidden);
    expect(await readsIn(0)).toBe(0);
    expect(await readsIn(LIVE_TRANSCRIPT_POLL_INTERVAL_MS)).toBe(1);
  });

  it("starts no second read when the tab is hidden or shown while one is on its way", async () => {
    getTranscriptUtterances.mockReturnValue(new Promise(() => {}));
    renderHook(() => useLiveTranscript(buildRecording()));
    for (const hidden of [true, false]) setTabHidden(hidden);
    await advance(LIVE_TRANSCRIPT_READ_TIMEOUT_MS - 1);
    expect(getTranscriptUtterances).toHaveBeenCalledTimes(1);
  });

  it.each(["answers", "fails"])("drops a read for another recording that %s after the page has moved on", async (how) => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => undefined);
    let settle!: () => void;
    getTranscriptUtterances
      .mockReturnValueOnce(new Promise((resolve, reject) => {
        settle = () => how === "answers"
          ? resolve(buildDelta(9, [buildUtterance("a", 0, "the other meeting", 9)])) : reject(new Error("502"));
      }))
      .mockResolvedValue(buildDelta(4, [buildUtterance("b", 0, "this meeting", 4)]));
    const { result, rerender } = renderHook(({ id }) => useLiveTranscript(buildRecording({ id })),
      { initialProps: { id: "rec-1" } });
    rerender({ id: "rec-2" });
    await act(async () => settle());
    await advance(5 * LIVE_TRANSCRIPT_POLL_INTERVAL_MS);

    expect(result.current.segments.map((segment) => segment.text)).toEqual(["this meeting"]);
    expect(getTranscriptUtterances.mock.calls.map(([id]) => id)).toEqual(["rec-1", ...Array(6).fill("rec-2")]);
    expect(consoleError).not.toHaveBeenCalled();
  });

  it("reads no whole transcript in ten minutes, and one after fifteen as a net for faults", async () => {
    let cursor = 4;
    getTranscriptUtterances.mockImplementation(async (_id: string, afterRevision?: number) =>
      afterRevision === undefined
        ? buildDelta(cursor, [{ ...buildUtterance("a", 0, "first line", 4), speaker: cursor > 4 ? "SPEAKER_01" : "UNKNOWN" }])
        // Never returned, as only a fault could have it.
        : buildDelta(cursor += 1, []));

    const { result } = renderHook(() => useLiveTranscript(buildRecording()));
    await flushPendingRequests();
    await advance(10 * 60_000);
    const asked = askedFrom();
    expect(asked).toHaveLength(1 + 10 * 60_000 / LIVE_TRANSCRIPT_POLL_INTERVAL_MS);
    expect(asked.slice(1)).not.toContain(undefined);
    expect(result.current.segments[0].speaker).toBe("UNKNOWN");

    await advance(LIVE_TRANSCRIPT_FULL_READ_INTERVAL_MS - 10 * 60_000);
    expect(askedFrom().filter((from) => from === undefined)).toHaveLength(2);
    expect(result.current.segments[0].speaker).toBe("SPEAKER_01");
  });

  it("starts no read while one is in flight, so a slow full read cannot undo a newer delta", async () => {
    // The server's line changes after the full read has started.
    const server = { revision: 4, text: "older" };
    let landFullRead: (delta: ReturnType<typeof buildDelta>) => void = () => {};
    const shown: string[] = [];
    getTranscriptUtterances.mockImplementation(
      async (_recordingId: string, afterRevision?: number) => {
        if (afterRevision === undefined) {
          return new Promise((resolve) => {
            landFullRead = resolve;
          });
        }
        return buildDelta(
          server.revision,
          afterRevision < server.revision
            ? [buildUtterance("a", 0, server.text, server.revision)]
            : [],
        );
      },
    );
    renderHook(() => {
      const live = useLiveTranscript(buildRecording());
      shown.push(live.segments.map((segment) => segment.text).join());
      return live;
    });
    await flushPendingRequests();
    Object.assign(server, { revision: 6, text: "newer" });

    await advance(5 * LIVE_TRANSCRIPT_POLL_INTERVAL_MS);
    expect(getTranscriptUtterances).toHaveBeenCalledTimes(1);
    await act(async () => {
      landFullRead(buildDelta(4, [buildUtterance("a", 0, "older", 4)]));
    });
    await advance(5 * LIVE_TRANSCRIPT_POLL_INTERVAL_MS);

    expect(askedFrom()).toEqual([undefined, 4]);
    expect(shown.at(-1)).toBe("newer");
    expect(shown.slice(shown.indexOf("newer"))).not.toContain("older");
  });

  it("reads the whole transcript when the cursor's events are gone, until it has it", async () => {
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    getTranscriptUtterances
      .mockResolvedValueOnce(buildDelta(9, [buildUtterance("a", 0, "replaced since", 9)]))
      .mockResolvedValueOnce(buildDelta(3, []))
      .mockRejectedValueOnce(new Error("502"))
      .mockResolvedValueOnce(buildDelta(3, [buildUtterance("b", 0, "its replacement", 3)]))
      .mockResolvedValue(buildDelta(3, []));
    const { result } = renderHook(() => useLiveTranscript(buildRecording()));
    await flushPendingRequests();
    await advanceOnePoll();
    expect(askedFrom()).toEqual([undefined, 9, undefined]);
    await advance(LIVE_TRANSCRIPT_RETRY_MS);

    expect(askedFrom()).toEqual([undefined, 9, undefined, undefined]);
    expect(result.current.segments.map((segment) => segment.text)).toEqual(["its replacement"]);
    await advanceOnePoll();
    expect(askedFrom().at(-1)).toBe(3);
  });

  it.each(["another event has its number", "no event has it"])(
    "reads the whole transcript once when a restore took the cursor's event and %s", async (now) => {
      // Restored from a backup during an outage, the meeting went on: its new
      // events passed the cursor before the page could ask again.
      const at = (revision: number) => ({ revision_at: `event ${revision}` });
      getTranscriptUtterances
        .mockResolvedValueOnce({ ...buildDelta(9, [buildUtterance("a", 0, "kept", 5), buildUtterance("b", 2, "lost", 9)]), ...at(9) })
        .mockResolvedValueOnce({ ...buildDelta(9, []), ...at(9), after_revision_at: "event 9" })
        .mockResolvedValueOnce({
          ...buildDelta(12, [buildUtterance("d", 6, "said last", 12)]), ...at(12),
          ...(now === "no event has it" ? {} : { after_revision_at: "event 9, written later" }),
        })
        .mockResolvedValueOnce({
          ...buildDelta(12, [buildUtterance("a", 0, "kept", 5), buildUtterance("c", 4, "said since", 8), buildUtterance("d", 6, "said last", 12)]),
          ...at(12),
        })
        .mockResolvedValue({ ...buildDelta(12, []), ...at(12), after_revision_at: "event 12" });
      const { result } = renderHook(() => useLiveTranscript(buildRecording()));
      await flushPendingRequests();
      await advanceOnePoll();
      expect(askedFrom()).toEqual([undefined, 9]);
      await advanceOnePoll();

      expect(askedFrom()).toEqual([undefined, 9, 9, undefined]);
      expect(result.current.segments.map((segment) => segment.text)).toEqual(["kept", "said since", "said last"]);
      await advance(5 * 60_000);
      expect(askedFrom().filter((from) => from === undefined)).toHaveLength(2);
    });

  it("replaces an import's saved words by its lines, which come under other ids", async () => {
    // Opened between the words being saved and the speakers being published.
    getTranscriptUtterances
      .mockResolvedValueOnce(buildDelta(0, [buildUtterance("legacy-0", 0, "Hello all", 1), buildUtterance("legacy-1", 5, "Shall we start", 1)]))
      .mockResolvedValueOnce(buildDelta(0, []))
      .mockResolvedValueOnce(buildDelta(6, [buildUtterance("a", 0, "Hello all", 1), buildUtterance("b", 5, "Shall we start", 1)]))
      .mockResolvedValue(buildDelta(6, []));
    const { result } = renderHook(() => useLiveTranscript(buildRecording({ status: RecordingStatus.PROCESSING })));
    await flushPendingRequests();
    await advanceOnePoll();
    expect(result.current.segments.map((segment) => segment.id)).toEqual(["legacy-0", "legacy-1"]);
    await advanceOnePoll();
    expect(result.current.segments.map((segment) => segment.id)).toEqual(["a", "b"]);
    await advanceOnePoll();
    expect(askedFrom()).toEqual([undefined, 0, 0, 6]);
  });

  it("reads the whole transcript when settling turns on, so finished lines stop waiting for a lock", async () => {
    // Recorded on the CPU, then resumed on a GPU worker: the old lines changed with no event.
    const server = { settling_required: false };
    getTranscriptUtterances.mockImplementation(async (_id: string, afterRevision?: number) => ({
      ...buildDelta(4, afterRevision === undefined
        ? [{ ...buildUtterance("a", 0, "first line", 4), ...(server.settling_required ? { locked: true } : {}) }] : []),
      ...server,
    }));
    const { result } = renderHook(() => useLiveTranscript(buildRecording()));
    await flushPendingRequests();
    await advance(60_000);
    server.settling_required = true;
    await advance(3 * LIVE_TRANSCRIPT_POLL_INTERVAL_MS);

    expect(result.current.segments.map(lineIsSettling)).toEqual([false]);
    expect(askedFrom().filter((from) => from === undefined)).toHaveLength(2);
  });

  describe("when a line loses a speaker that other lines list as overlapping", () => {
    const line = (id: string, start: number, speaker: string, overlapping: string[] = []) => ({
      ...buildUtterance(id, start, `line ${id}`, 4), speaker, overlapping_speakers: overlapping,
    });

    it("reads the whole transcript every 30 s at most, and once more after the last change", async () => {
      // Reassigning a line relabels its neighbours' overlaps with no event.
      let revision = 4;
      let speaker = "SPEAKER_01";
      let changing = true;
      getTranscriptUtterances.mockImplementation(async (_id: string, afterRevision?: number) => {
        if (changing) {
          revision += 1;
          speaker = `SPEAKER_0${1 + (revision % 2)}`;
        }
        const changed = line("b", 0.5, speaker);
        return buildDelta(revision, afterRevision === undefined ? [line("a", 0, "SPEAKER_00", [speaker]), changed]
          : afterRevision < revision ? [changed] : []);
      });
      const { result } = renderHook(() => useLiveTranscript(buildRecording()));
      await flushPendingRequests();
      await advance(2 * LIVE_TRANSCRIPT_RELABEL_READ_INTERVAL_MS + 5000);
      expect(askedFrom().filter((from) => from === undefined)).toHaveLength(3);

      changing = false;
      const labels = () => [result.current.segments[0].overlapping_speakers, [result.current.segments[1].speaker]];
      await advance(LIVE_TRANSCRIPT_RELABEL_READ_INTERVAL_MS);
      expect(labels()[0]).toEqual(labels()[1]);
      expect(askedFrom().filter((from) => from === undefined)).toHaveLength(4);
      await advance(5 * 60_000);
      expect(askedFrom().filter((from) => from === undefined)).toHaveLength(4);
    });

    it("reads nothing more when the two lines were not spoken at the same time", async () => {
      getTranscriptUtterances
        .mockResolvedValueOnce(buildDelta(4, [
          line("a", 0, "SPEAKER_00", ["SPEAKER_01"]), line("b", 0.5, "SPEAKER_01"), line("c", 9, "SPEAKER_01"),
        ]))
        .mockResolvedValueOnce(buildDelta(5, [line("c", 9, "SPEAKER_02")]))
        .mockResolvedValue(buildDelta(5, []));
      renderHook(() => useLiveTranscript(buildRecording()));
      await flushPendingRequests();
      await advance(2 * LIVE_TRANSCRIPT_RELABEL_READ_INTERVAL_MS);
      expect(askedFrom().filter((from) => from === undefined)).toHaveLength(1);
    });
  });

  it("keeps a name given while a read was on its way, whatever that read says", async () => {
    let answer!: (value: object) => void;
    const names = (name: string) => ({ ...buildDelta(4, []), live_speaker_names: { LIVE_PROVISIONAL_1: name } });
    getTranscriptUtterances
      .mockResolvedValueOnce(names("Alex"))
      .mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }))
      .mockReturnValue(new Promise(() => {}));
    const { result } = renderHook(() => useLiveTranscript(buildRecording()));
    await flushPendingRequests();
    await advanceOnePoll();
    act(() => {
      result.current.applyLiveSpeakerNames({ LIVE_PROVISIONAL_1: "Alexis" });
      result.current.refresh();
    });
    await act(async () => answer(names("Alex")));

    // The read that follows has not answered yet.
    expect(getTranscriptUtterances).toHaveBeenCalledTimes(3);
    expect(result.current.liveSpeakerNames).toEqual({ LIVE_PROVISIONAL_1: "Alexis" });
  });

  it("abandons a read that never answers, so the feed keeps going", async () => {
    // A dropped connection: the API client sets no timeout of its own.
    let stalled = false;
    let hung: AbortSignal | undefined;
    let answerLate!: (delta: ReturnType<typeof buildDelta>) => void;
    getTranscriptUtterances.mockImplementation(
      (_recordingId: string, afterRevision?: number, signal?: AbortSignal) => {
        if (afterRevision === 4 && !stalled) {
          stalled = true;
          hung = signal;
          return new Promise((resolve) => { answerLate = resolve; });
        }
        return Promise.resolve(
          afterRevision === undefined
            ? buildDelta(4, [buildUtterance("a", 0, "first line", 4)])
            : buildDelta(5, [buildUtterance("b", 5, "after the stall", 5)]),
        );
      },
    );

    const { result } = renderHook(() => useLiveTranscript(buildRecording()));
    await flushPendingRequests();
    await advanceOnePoll();
    const calls = getTranscriptUtterances.mock.calls.length;

    await advance(LIVE_TRANSCRIPT_READ_TIMEOUT_MS + LIVE_TRANSCRIPT_RETRY_MS);
    await advanceOnePoll();
    await act(async () => answerLate(buildDelta(9, [buildUtterance("a", 0, "far too late", 9)])));

    expect(getTranscriptUtterances.mock.calls.length).toBeGreaterThan(calls);
    expect(result.current.segments.map((segment) => segment.text)).toEqual([
      "first line",
      "after the stall",
    ]);
    // The abandoned request is cancelled, not left open.
    expect(hung?.aborted).toBe(true);
  });

  it("keeps the same cursor through Stop and pipeline processing, then stops when settled", async () => {
    getTranscriptUtterances.mockResolvedValue(
      buildDelta(1, [buildUtterance("a", 0, "line", 1)]),
    );

    const { result, rerender } = renderHook(
      ({ recording }: { recording: Recording }) =>
        useLiveTranscript(recording),
      { initialProps: { recording: buildRecording() } },
    );

    await flushPendingRequests();
    expect(result.current.hasLoaded).toBe(true);
    const callsWhileLive = getTranscriptUtterances.mock.calls.length;

    rerender({
      recording: buildRecording({
        status: RecordingStatus.QUEUED,
        client_status: ClientStatus.IDLE,
      }),
    });

    await advanceOnePoll();
    expect(getTranscriptUtterances.mock.calls.length).toBe(callsWhileLive + 1);
    expect(getTranscriptUtterances).toHaveBeenLastCalledWith("rec-1", 1, expect.any(AbortSignal));
    rerender({ recording: buildRecording({ status: RecordingStatus.PROCESSING, client_status: ClientStatus.IDLE }) });
    await advanceOnePoll();
    expect(getTranscriptUtterances).toHaveBeenLastCalledWith("rec-1", 1, expect.any(AbortSignal));
    const callsInPipeline = getTranscriptUtterances.mock.calls.length;
    rerender({ recording: buildRecording({ status: RecordingStatus.PROCESSED, client_status: ClientStatus.IDLE }) });
    await advanceOnePoll();

    expect(getTranscriptUtterances.mock.calls.length).toBe(callsInPipeline);
  });

  it("reads an importing file without treating it as a browser capture", async () => {
    getTranscriptUtterances.mockResolvedValue(buildDelta(1, [buildUtterance("a", 0, "Imported", 1)]));
    const { result } = renderHook(() => useLiveTranscript(buildRecording({ client_status: undefined })));
    await flushPendingRequests();
    expect(result.current.segments[0].text).toBe("Imported");
    await advanceOnePoll();
    expect(getTranscriptUtterances).toHaveBeenLastCalledWith("rec-1", 1, expect.any(AbortSignal));
  });

  it("shows the live names every read carries, and a rename's at once", async () => {
    getTranscriptUtterances
      .mockResolvedValueOnce({
        ...buildDelta(4, [buildUtterance("a", 0, "first line", 4)]),
        live_speaker_names: { LIVE_PROVISIONAL_1: "Alex" },
      })
      // A delta with no new line still carries the names whole.
      .mockResolvedValueOnce({
        ...buildDelta(4, []),
        live_speaker_names: { LIVE_PROVISIONAL_1: "Alexis", LIVE_PROVISIONAL_2: "Blair" },
      });

    const { result } = renderHook(() => useLiveTranscript(buildRecording()));

    await flushPendingRequests();
    expect(result.current.liveSpeakerNames).toEqual({ LIVE_PROVISIONAL_1: "Alex" });

    act(() => {
      result.current.applyLiveSpeakerNames({ LIVE_PROVISIONAL_1: "Alexis" });
    });
    expect(result.current.liveSpeakerNames).toEqual({ LIVE_PROVISIONAL_1: "Alexis" });

    await advanceOnePoll();
    expect(result.current.liveSpeakerNames).toEqual({
      LIVE_PROVISIONAL_1: "Alexis",
      LIVE_PROVISIONAL_2: "Blair",
    });
    expect(result.current.segments.map((segment) => segment.text)).toEqual([
      "first line",
    ]);
  });

  it("keeps the same names object across idle polls, so the panel does not re-render", async () => {
    // Every answer is a new object, as from the network.
    let names: Record<string, string> = {};
    getTranscriptUtterances.mockImplementation(async () => ({
      ...buildDelta(4, []),
      live_speaker_names: { ...names },
    }));

    const { result } = renderHook(() => useLiveTranscript(buildRecording()));
    await flushPendingRequests();
    const empty = result.current.liveSpeakerNames;
    await advanceOnePoll();
    expect(result.current.liveSpeakerNames).toBe(empty);

    names = { LIVE_PROVISIONAL_1: "Alex" };
    await advanceOnePoll();
    const named = result.current.liveSpeakerNames;
    expect(named).toEqual({ LIVE_PROVISIONAL_1: "Alex" });
    await advanceOnePoll();
    expect(result.current.liveSpeakerNames).toBe(named);

    names = { LIVE_PROVISIONAL_1: "Alexis" };
    await advanceOnePoll();
    expect(result.current.liveSpeakerNames).toEqual({ LIVE_PROVISIONAL_1: "Alexis" });
  });

  it("clears the live names when a later poll returns an empty map", async () => {
    getTranscriptUtterances
      .mockResolvedValueOnce({
        ...buildDelta(4, []),
        live_speaker_names: { LIVE_PROVISIONAL_1: "Alex" },
      })
      .mockResolvedValueOnce({
        ...buildDelta(4, []),
        live_speaker_names: {},
      });

    const { result } = renderHook(() => useLiveTranscript(buildRecording()));
    const empty = result.current.liveSpeakerNames;

    await flushPendingRequests();
    expect(result.current.liveSpeakerNames).toEqual({ LIVE_PROVISIONAL_1: "Alex" });

    await advanceOnePoll();
    expect(result.current.liveSpeakerNames).toEqual({});
    expect(result.current.liveSpeakerNames).toBe(empty);
  });
  describe("when another client merges two speakers", () => {
    const line = (id: string, start: number, speaker: string, overlapping: string[] = []) => ({
      ...buildUtterance(id, start, `line ${id}`, 4), speaker, overlapping_speakers: overlapping,
    });
    const merged = { merged_speakers: { SPEAKER_02: "SPEAKER_01" } };
    // No line of SPEAKER_02's is spoken while the first two are.
    const before = [
      line("a", 0, "SPEAKER_00", ["SPEAKER_02"]), line("b", 2, "SPEAKER_01", ["SPEAKER_02", "SPEAKER_00"]), line("c", 9, "SPEAKER_02"),
    ];
    const overlaps = (result: { current: ReturnType<typeof useLiveTranscript> }) =>
      result.current.segments.map((segment) => segment.overlapping_speakers);

    it("follows the merge in the lines it holds, with no read of the whole transcript", async () => {
      getTranscriptUtterances
        .mockResolvedValueOnce(buildDelta(4, before))
        .mockResolvedValueOnce({
          ...buildDelta(5, [line("c", 9, "SPEAKER_01"), line("d", 12, "SPEAKER_00", ["SPEAKER_01"])]), ...merged,
        })
        // SPEAKER_01 then joins another speaker: SPEAKER_02 goes with it.
        .mockResolvedValue({ ...buildDelta(5, []), merged_speakers: { SPEAKER_02: "SPEAKER_03", SPEAKER_01: "SPEAKER_03" } });
      const { result } = renderHook(() => useLiveTranscript(buildRecording()));
      await flushPendingRequests();
      expect(overlaps(result)).toEqual([["SPEAKER_02"], ["SPEAKER_02", "SPEAKER_00"], []]);

      await advanceOnePoll();
      expect(overlaps(result)).toEqual([["SPEAKER_01"], ["SPEAKER_00"], [], ["SPEAKER_01"]]);
      const shown = result.current.segments[2];
      await advanceOnePoll();
      expect(overlaps(result)).toEqual([["SPEAKER_03"], ["SPEAKER_03", "SPEAKER_00"], [], ["SPEAKER_03"]]);
      expect(result.current.segments[2]).toBe(shown);

      await advance(5 * 60_000);
      expect(askedFrom().filter((from) => from === undefined)).toHaveLength(1);
    });

    it.each([
      ["another speaker's line", "SPEAKER_00", ["SPEAKER_01"]],
      ["the other merged speaker's line, which could not list its own", "SPEAKER_01", []],
    ])("reads the whole transcript once when the merge of who talked over %s is undone", async (_line, speaker, whileMerged) => {
      let undone = false;
      getTranscriptUtterances.mockImplementation(async (_id: string, afterRevision?: number) => ({
        ...buildDelta(5, afterRevision === undefined ? [line("a", 0, speaker, undone ? ["SPEAKER_02"] : whileMerged)] : []),
        ...(undone ? {} : merged),
      }));
      const { result } = renderHook(() => useLiveTranscript(buildRecording()));
      await flushPendingRequests();
      await advance(60_000);
      undone = true;
      await advance(3 * LIVE_TRANSCRIPT_POLL_INTERVAL_MS);

      expect(overlaps(result)).toEqual([["SPEAKER_02"]]);
      await advance(5 * 60_000);
      expect(askedFrom().filter((from) => from === undefined)).toHaveLength(2);
    });

    it("reads nothing more when the merge undone is of nobody in the lines", async () => {
      getTranscriptUtterances
        .mockResolvedValueOnce({ ...buildDelta(5, [line("a", 0, "SPEAKER_03", ["SPEAKER_00"])]), ...merged })
        .mockResolvedValue(buildDelta(5, []));
      renderHook(() => useLiveTranscript(buildRecording()));
      await flushPendingRequests();
      await advance(5 * 60_000);
      expect(askedFrom().filter((from) => from === undefined)).toHaveLength(1);
    });
  });

  it("reads a merged live label's lines as the label it joined, and a merge's answer at once", async () => {
    const line = (id: string, start: number, speaker: string, overlapping?: string[]) => ({
      ...buildUtterance(id, start, `line ${id}`, 4), speaker,
      ...(overlapping ? { overlapping_speakers: overlapping } : {}),
    });
    const lines = [
      line("a", 0, "LIVE_PROVISIONAL_1"),
      line("b", 2, "LIVE_PROVISIONAL_3", ["LIVE_PROVISIONAL_1", "LIVE_PROVISIONAL_2"]),
      line("c", 4, "LIVE_PROVISIONAL_2", ["LIVE_PROVISIONAL_3"]),
    ];
    getTranscriptUtterances
      .mockResolvedValueOnce(buildDelta(4, lines))
      // The merge rewrote no line: a delta with none still carries it.
      .mockResolvedValueOnce({ ...buildDelta(4, []), live_speaker_merges: { LIVE_PROVISIONAL_3: "LIVE_PROVISIONAL_1" } });

    const { result } = renderHook(() => useLiveTranscript(buildRecording()));
    await flushPendingRequests();
    expect(result.current.segments.map((segment) => segment.speaker))
      .toEqual(["LIVE_PROVISIONAL_1", "LIVE_PROVISIONAL_3", "LIVE_PROVISIONAL_2"]);

    act(() => {
      result.current.applyLiveSpeakerMerges?.({ LIVE_PROVISIONAL_3: "LIVE_PROVISIONAL_1" });
    });
    const shown = result.current.segments;
    expect(shown.map((segment) => segment.speaker))
      .toEqual(["LIVE_PROVISIONAL_1", "LIVE_PROVISIONAL_1", "LIVE_PROVISIONAL_2"]);
    // An overlap with the merged label reads as the speaker it joined, and a
    // line never overlaps itself.
    expect(shown[1].overlapping_speakers).toEqual(["LIVE_PROVISIONAL_2"]);
    expect(shown[2].overlapping_speakers).toEqual(["LIVE_PROVISIONAL_1"]);

    await advanceOnePoll();
    expect(result.current.liveSpeakerMerges).toEqual({ LIVE_PROVISIONAL_3: "LIVE_PROVISIONAL_1" });
    expect(result.current.segments.map((segment) => segment.speaker))
      .toEqual(["LIVE_PROVISIONAL_1", "LIVE_PROVISIONAL_1", "LIVE_PROVISIONAL_2"]);
  });
  it("keeps a merged line the same object when a read only adds another line", async () => {
    const line = (id: string, start: number, speaker: string) => ({
      ...buildUtterance(id, start, `line ${id}`, 4), speaker,
    });
    const merges = { live_speaker_merges: { LIVE_PROVISIONAL_3: "LIVE_PROVISIONAL_1" } };
    getTranscriptUtterances
      .mockResolvedValueOnce({ ...buildDelta(4, [line("a", 0, "LIVE_PROVISIONAL_3"), line("b", 2, "LIVE_PROVISIONAL_1")]), ...merges })
      .mockResolvedValueOnce({ ...buildDelta(5, [{ ...line("c", 4, "LIVE_PROVISIONAL_3"), revision: 5 }]), ...merges });

    const { result } = renderHook(() => useLiveTranscript(buildRecording()));
    await flushPendingRequests();
    const [mergedBefore, plainBefore] = result.current.segments;
    expect(mergedBefore.speaker).toBe("LIVE_PROVISIONAL_1");

    await advanceOnePoll();
    const after = result.current.segments;
    expect(after.map((segment) => segment.speaker))
      .toEqual(["LIVE_PROVISIONAL_1", "LIVE_PROVISIONAL_1", "LIVE_PROVISIONAL_1"]);
    // Lines redraw by identity: only the new line is a new object.
    expect(after[0]).toBe(mergedBefore);
    expect(after[1]).toBe(plainBefore);

    // A new merge shows every line afresh.
    act(() => {
      result.current.applyLiveSpeakerMerges?.({ LIVE_PROVISIONAL_3: "LIVE_PROVISIONAL_2" });
    });
    expect(result.current.segments[0]).not.toBe(mergedBefore);
    expect(result.current.segments[0].speaker).toBe("LIVE_PROVISIONAL_2");
  });

  it("reads suggestions on unchanged deltas, preserves their identity, and clears them on empty reads", async () => {
    const suggestion = { LIVE_PROVISIONAL_1: "Alex" };
    getTranscriptUtterances
      .mockResolvedValueOnce({ ...buildDelta(4, []), live_speaker_suggestions: suggestion })
      .mockResolvedValueOnce({ ...buildDelta(4, []), live_speaker_suggestions: { ...suggestion } })
      .mockResolvedValueOnce({ ...buildDelta(4, []), live_speaker_suggestions: {} });
    const { result } = renderHook(() => useLiveTranscript(buildRecording()));
    await flushPendingRequests();
    const pending = result.current.liveSpeakerSuggestions;
    expect(pending).toEqual(suggestion);
    expect(result.current.liveSpeakerNames).toEqual({});
    await advanceOnePoll();
    expect(result.current.liveSpeakerSuggestions).toBe(pending);
    await advanceOnePoll();
    expect(result.current.liveSpeakerSuggestions).toEqual({});
  });

  it("reads where each suggestion came from on every read", async () => {
    getTranscriptUtterances
      .mockResolvedValueOnce({ ...buildDelta(4, []), live_speaker_suggestions: { LIVE_PROVISIONAL_1: "Priya" },
        live_speaker_suggestion_sources: { LIVE_PROVISIONAL_1: "llm" } })
      .mockResolvedValueOnce({ ...buildDelta(4, []), live_speaker_suggestions: {} });
    const { result } = renderHook(() => useLiveTranscript(buildRecording()));
    await flushPendingRequests();
    expect(result.current.liveSpeakerSuggestionSources).toEqual({ LIVE_PROVISIONAL_1: "llm" });
    await advanceOnePoll();
    expect(result.current.liveSpeakerSuggestionSources).toEqual({});
  });

  it("reads where each suggestion was heard, keeping one object while it holds", async () => {
    const heard = { ...buildDelta(4, []), live_speaker_suggestions: { LIVE_PROVISIONAL_1: "Alex" } };
    getTranscriptUtterances
      .mockResolvedValueOnce({ ...heard, live_speaker_suggestion_starts: { LIVE_PROVISIONAL_1: 9.5 } })
      .mockResolvedValueOnce({ ...heard, live_speaker_suggestion_starts: { LIVE_PROVISIONAL_1: 9.5 } })
      .mockResolvedValueOnce({ ...buildDelta(4, []), live_speaker_suggestions: {} });
    const { result } = renderHook(() => useLiveTranscript(buildRecording()));
    await flushPendingRequests();
    const starts = result.current.liveSpeakerSuggestionStarts;
    expect(starts).toEqual({ LIVE_PROVISIONAL_1: 9.5 });
    await advanceOnePoll();
    expect(result.current.liveSpeakerSuggestionStarts).toBe(starts);
    await advanceOnePoll();
    expect(result.current.liveSpeakerSuggestionStarts).toEqual({});
  });

  it("hides an accepted label immediately and resets suggestions when switching recordings", async () => {
    getTranscriptUtterances.mockResolvedValue({ ...buildDelta(4, []),
      live_speaker_suggestions: { LIVE_PROVISIONAL_1: "Alex", LIVE_PROVISIONAL_2: "Blair" } });
    const { result, rerender } = renderHook(({ recording }) => useLiveTranscript(recording),
      { initialProps: { recording: buildRecording() } });
    await flushPendingRequests();
    act(() => result.current.applyLiveSpeakerNames({ LIVE_PROVISIONAL_1: "Alex" }));
    expect(result.current.liveSpeakerSuggestions).toEqual({ LIVE_PROVISIONAL_2: "Blair" });
    getTranscriptUtterances.mockReturnValue(new Promise(() => {}));
    rerender({ recording: buildRecording({ id: "rec-2" }) });
    expect(result.current.liveSpeakerSuggestions).toEqual({});
  });
});
