"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useOnDepsChange } from "@/lib/useOnDepsChange";

import { getTranscriptUtterances } from "@/lib/api/transcript";
import { RecordingStatus } from "@/types";
import {
  applyTranscriptDelta,
  LocalTranscriptState,
} from "@/lib/transcriptState";
import {
  Recording, RecordingSpeaker, SpeakerNameSource, TranscriptSegment, TranscriptUtteranceList,
} from "@/types";

/**
 * How often the feed asks for what changed, while its tab is on screen.
 *
 * The server has the words about 0.2 s after a segment of audio is stored, so
 * this wait is most of what the page adds to the time between speech and its
 * text. A poll reads and sends only the lines that changed (#1375), so asking
 * three times as often costs less than the regular full read it replaced.
 */
export const LIVE_TRANSCRIPT_POLL_INTERVAL_MS = 1000;

/** How often it asks while the tab is hidden, where nobody is reading the text. */
export const LIVE_TRANSCRIPT_HIDDEN_POLL_INTERVAL_MS = 3000;

/**
 * How long after the last read of the whole transcript the next poll repeats it.
 *
 * A net for faults, since a poll misses no event. Its cursor is the highest
 * event id it has seen, and everything that writes an event holds the
 * recording's publication fence until it commits, so ids commit in order and
 * none turns up behind the cursor. A full read of a three-hour meeting is 6 MB
 * and most of a second of the API, which every upload waits for, so it is rare.
 */
export const LIVE_TRANSCRIPT_FULL_READ_INTERVAL_MS = 15 * 60_000;

/**
 * The same, once a poll shows that held lines changed without an event. A
 * meeting where people keep talking over each other can show it every second.
 * Doubled each time such a read fails, up to the interval above.
 */
export const LIVE_TRANSCRIPT_RELABEL_READ_INTERVAL_MS = 30_000;

/** The rest after a failed read, doubled each time the next one fails too. */
export const LIVE_TRANSCRIPT_RETRY_MS = 2000;

/** The longest rest between reads of a server that keeps failing. */
export const LIVE_TRANSCRIPT_RETRY_MAX_MS = 16_000;

/**
 * A read that has not answered by now is abandoned and aborted.
 *
 * Only one read runs at a time, so a request that never answers (a dropped
 * connection; the API client sets no timeout) would otherwise stop the feed for
 * the rest of the capture. A full read of a long meeting on a busy box fits;
 * on one where it does not, the lines go on by cursor.
 */
export const LIVE_TRANSCRIPT_READ_TIMEOUT_MS = 15_000;

/**
 * How long the lane must read as caught up, from the first read that finds it
 * so, before the behind notice clears (issue #812). The lane writes
 * `live/state.json` only when a run ends, so for runs of length T the lag a
 * read measures swings between about T and 2T and stays under the 20 s
 * threshold only for the first 20 s less T after each run ends. Holding on for
 * longer than the slowest run that can raise the notice outlasts that window,
 * so the notice holds steady instead of re-announcing and shifting the
 * transcript every run. Time rather than a count of reads, since a refresh
 * adds reads between polls. The cost is that it can stay up to about 20 s
 * after the lane catches up.
 */
export const LIVE_BEHIND_CLEAR_MS = 20_000;

export interface LiveTranscript {
  speakers: readonly RecordingSpeaker[];
  refresh: () => void;
  segments: TranscriptSegment[];
  /** False until the first fetch resolves, so callers can tell empty from unknown. */
  hasLoaded: boolean;
  /** Live label -> the name the user gave it, as the last read or rename said. */
  liveSpeakerNames: Readonly<Record<string, string>>;
  /** Shows the names a rename answered with, ahead of the next read. */
  applyLiveSpeakerNames: (names: Record<string, string>) => void;
  /**
   * Live label -> the live label the user merged it into. `segments` already
   * read a merged label's lines as the label it joined.
   */
  liveSpeakerMerges?: Readonly<Record<string, string>>;
  /** Shows the merges a merge answered with, ahead of the next read. */
  applyLiveSpeakerMerges?: (merges: Record<string, string>) => void;
  /**
   * A read said live transcription is behind the uploads, and the reads since
   * have not found it caught up for {@link LIVE_BEHIND_CLEAR_MS}.
   */
  liveBehind?: boolean;
  liveSpeakerSuggestions?: Readonly<Record<string, string>>;
  liveSpeakerSuggestionSources?: Readonly<Record<string, SpeakerNameSource>>;
  /** Where each pending name was heard, in seconds, when the read says. */
  liveSpeakerSuggestionStarts?: Readonly<Record<string, number>>;
  applyLiveSpeakerSuggestions?: (suggestions: Record<string, string>) => void;
}

const NO_NAMES: Readonly<Record<string, never>> = {};

/**
 * `next`, or `previous` when it holds the same names: every poll answers with
 * a new object, and a new one would re-render the panel each time.
 */
function sameOrNext<T extends string | number>(
  previous: Readonly<Record<string, T>>,
  next: Readonly<Record<string, T>> | undefined,
): Readonly<Record<string, T>> {
  const entries = Object.entries(next ?? {});
  if (entries.length === 0) return NO_NAMES;
  const unchanged =
    entries.length === Object.keys(previous).length &&
    entries.every(([label, name]) => previous[label] === name);
  return unchanged ? previous : (next as Readonly<Record<string, T>>);
}

const retryRestMs = (failures: number): number =>
  Math.min(LIVE_TRANSCRIPT_RETRY_MS * 2 ** (failures - 1), LIVE_TRANSCRIPT_RETRY_MAX_MS);

/**
 * Whether `delta` changes lines it does not bring, which only a full read shows.
 *
 * - Settling turned on: a capture that ran without it resumed on a worker that
 *   settles. The whole lines written before then read as locked, and until they
 *   do the page takes them for lines still settling.
 * - A line has another speaker, and a line spoken at the same time still lists
 *   the old one as talking over it. The server relabels those overlaps too.
 * - Speakers merged before (`merged`) were taken apart, and a line may list the
 *   one they had become. The page cannot tell which of them it was. A new merge
 *   it follows by itself (`showMerged`).
 */
function changesOtherLines(
  held: readonly TranscriptSegment[],
  delta: Pick<TranscriptUtteranceList, "settling_required" | "utterances" | "merged_speakers">,
  merged: Readonly<Record<string, string>>,
): boolean {
  if (delta.settling_required && held.some((line) => !line.settling_required)) return true;
  const now = delta.merged_speakers ?? {};
  const apart = new Set(Object.entries(merged)
    .filter(([label, into]) => now[label] !== (now[into] ?? into)).map(([, into]) => into));
  if (apart.size > 0 && held.some((line) => line.overlapping_speakers?.some((label) => apart.has(label)))) {
    return true;
  }
  if (delta.utterances.length === 0) return false;
  const brought = new Map(delta.utterances.map((utterance) => [utterance.id, utterance]));
  const overlapped = held.filter((line) => line.overlapping_speakers?.length && !brought.has(line.id ?? ""));
  if (overlapped.length === 0) return false;
  return held.some(({ id, speaker: was }) => {
    const now = id ? brought.get(id) : undefined;
    return now !== undefined && now.speaker !== was && overlapped.some((line) =>
      line.start < now.end && now.start < line.end && line.overlapping_speakers?.includes(was));
  });
}

/**
 * Live transcript feed for the in-flight recording view.
 *
 * Owns its own revision cursor and transcript state rather than sharing the
 * recording detail hook's. That hook's syncTranscriptState is a writer, not a
 * read: it pushes rolling speaker history and replaces the recording object on
 * every tick, and `recording` is a dependency of both of its poll effects, so
 * driving it during capture would tear down and recreate those intervals and
 * re-render the waveform subtree once per poll. Reading straight from the
 * utterances endpoint keeps this panel entirely out of that machinery, and
 * leaves the editor's undo history untouched.
 *
 * Read-only by construction: nothing here writes to the server or to any state
 * outside the hook. A rename made elsewhere hands its answer to
 * `applyLiveSpeakerNames`, so the new name shows before the next read.
 */
export function useLiveTranscript(
  recording: Recording | null | undefined,
  enabled = recording?.status === RecordingStatus.UPLOADING ||
    recording?.status === RecordingStatus.PAUSED ||
    recording?.status === RecordingStatus.QUEUED ||
    recording?.status === RecordingStatus.PROCESSING,
): LiveTranscript {
  const recordingId = recording?.id ?? null;
  const refreshRef = useRef<(() => void) | null>(null);

  const [segments, setSegments] = useState<TranscriptSegment[]>([]);
  const [speakers, setSpeakers] = useState<RecordingSpeaker[]>([]);
  const [hasLoaded, setHasLoaded] = useState(false);
  const [liveBehind, setLiveBehind] = useState(false);
  const [liveSpeakerNames, setLiveSpeakerNames] =
    useState<Readonly<Record<string, string>>>(NO_NAMES);
  const [liveSpeakerMerges, setLiveSpeakerMerges] =
    useState<Readonly<Record<string, string>>>(NO_NAMES);
  const [mergedSpeakers, setMergedSpeakers] =
    useState<Readonly<Record<string, string>>>(NO_NAMES);
  const [liveSpeakerSuggestions, setLiveSpeakerSuggestions] =
    useState<Readonly<Record<string, string>>>(NO_NAMES);
  const [liveSpeakerSuggestionSources, setLiveSpeakerSuggestionSources] =
    useState<Readonly<Record<string, SpeakerNameSource>>>(NO_NAMES);
  const [liveSpeakerSuggestionStarts, setLiveSpeakerSuggestionStarts] =
    useState<Readonly<Record<string, number>>>(NO_NAMES);
  const stateRef = useRef<LocalTranscriptState | null>(null);

  // A feed that starts, or restarts for another recording, shows nothing until
  // its first fetch lands, so one recording's lines never sit under another's.
  useOnDepsChange([recordingId, enabled], () => {
    if (!recordingId || enabled) {
      setSegments([]);
      setHasLoaded(false);
      setLiveBehind(false);
      setLiveSpeakerNames(NO_NAMES);
      setLiveSpeakerMerges(NO_NAMES);
      setMergedSpeakers(NO_NAMES);
      setLiveSpeakerSuggestions(NO_NAMES);
      setLiveSpeakerSuggestionSources(NO_NAMES);
      setLiveSpeakerSuggestionStarts(NO_NAMES);
      setSpeakers([]);
    }
  });

  useEffect(() => {
    if (!recordingId || !enabled) {
      return;
    }

    let cancelled = false;
    stateRef.current = null;
    // When the first of the reads in a row that found the lane caught up came.
    let caughtUpSince: number | null = null;
    // One read at a time, so no answer can land over a newer one. A change made
    // here while one runs asks for another straight after it.
    let inFlight = false;
    let readAgain = false;
    let failures = 0;
    // Whether the lines held can go on by cursor. If not, only a full read
    // helps, and one is tried until it succeeds. The other full reads are
    // spaced by when the last one ended, whether or not it answered, so that
    // one the server cannot finish does not hold up the text.
    let cursorHolds = false;
    // When the event the cursor names was written, as its read said.
    let cursorWrittenAt: string | undefined;
    let merged: Readonly<Record<string, string>> = NO_NAMES;
    let othersChanged = false;
    let relabelReadAfter = LIVE_TRANSCRIPT_RELABEL_READ_INTERVAL_MS;
    let lastFullReadAt = 0;
    let endedAt = 0;
    let tookMs = 0;
    let timer: ReturnType<typeof setTimeout> | undefined;

    const fetchLines = async (afterRevision: number | undefined) => {
      const controller = new AbortController();
      let timeout: ReturnType<typeof setTimeout> | undefined;
      const timedOut = new Promise<never>((_, reject) => {
        timeout = setTimeout(() => {
          controller.abort();
          reject(new Error("Live transcript read timed out"));
        }, LIVE_TRANSCRIPT_READ_TIMEOUT_MS);
      });
      try {
        // Raced as well as aborted: an answer that comes after the timeout is
        // dropped, so it cannot land over a newer read.
        return await Promise.race([
          getTranscriptUtterances(recordingId, afterRevision, controller.signal),
          timedOut,
        ]);
      } finally {
        clearTimeout(timeout);
      }
    };

    const show = (asked: "full" | "delta", delta: TranscriptUtteranceList) => {
      const held = stateRef.current;
      if (asked === "delta" && held &&
        (delta.revision < held.revision || delta.after_revision_at !== cursorWrittenAt)) {
        // The events the cursor counted are gone, so it no longer says what
        // changed: the lines were replaced as a whole, or the database was
        // restored. New events may have passed the cursor since, and even
        // taken its number, but not its time.
        cursorHolds = false;
        readAgain = true;
        return;
      }
      // Lines held at revision 0 are an import's saved words, which have no
      // events and other ids than the lines that replace them. Those come all
      // at once: an answer from 0 holds every line.
      const mode = held?.revision === 0 && delta.utterances.length > 0 ? "full" : asked;
      if (mode === "full") {
        cursorHolds = true;
        othersChanged = false;
        relabelReadAfter = LIVE_TRANSCRIPT_RELABEL_READ_INTERVAL_MS;
      } else if (held && changesOtherLines(held.segments, delta, merged)) {
        othersChanged = true;
      }
      cursorWrittenAt = delta.revision_at;
      merged = delta.merged_speakers ?? NO_NAMES;

      const nextState = applyTranscriptDelta({
        currentState: held,
        recordingId,
        fallbackSegments: [],
        delta,
        mode,
      });

      stateRef.current = nextState;
      setSegments(nextState.segments);
      setMergedSpeakers((previous) => sameOrNext(previous, delta.merged_speakers));
      setSpeakers((previous) => JSON.stringify(previous) === JSON.stringify(delta.speakers) ? previous : delta.speakers);
      if (delta.live_behind === true) {
        caughtUpSince = null;
        setLiveBehind(true);
      } else {
        const now = Date.now();
        caughtUpSince ??= now;
        if (now - caughtUpSince >= LIVE_BEHIND_CLEAR_MS) setLiveBehind(false);
      }
      setHasLoaded(true);
      // A name given here since this read was sent is on screen already, and
      // the read that follows this one carries it.
      if (readAgain) return;
      setLiveSpeakerNames((previous) =>
        sameOrNext(previous, delta.live_speaker_names),
      );
      setLiveSpeakerMerges((previous) =>
        sameOrNext(previous, delta.live_speaker_merges),
      );
      setLiveSpeakerSuggestions((previous) =>
        sameOrNext(previous, delta.live_speaker_suggestions),
      );
      setLiveSpeakerSuggestionSources((previous) =>
        sameOrNext(previous, delta.live_speaker_suggestion_sources),
      );
      setLiveSpeakerSuggestionStarts((previous) =>
        sameOrNext(previous, delta.live_speaker_suggestion_starts),
      );
    };

    // An interval runs from the start of one read to the start of the next. A
    // slow server rests at least as long as it took to answer, and a failing
    // one longer each time.
    const scheduleNext = () => {
      clearTimeout(timer);
      const interval = document.visibilityState === "hidden"
        ? LIVE_TRANSCRIPT_HIDDEN_POLL_INTERVAL_MS : LIVE_TRANSCRIPT_POLL_INTERVAL_MS;
      const rest = failures > 0 ? retryRestMs(failures) : Math.max(interval - tookMs, tookMs);
      timer = setTimeout(() => void read(), Math.max(0, endedAt + rest - performance.now()));
    };

    const read = async () => {
      clearTimeout(timer);
      inFlight = true;
      readAgain = false;
      const startedAt = performance.now();
      const fullReadAfter = othersChanged ? relabelReadAfter : LIVE_TRANSCRIPT_FULL_READ_INTERVAL_MS;
      const mode = !cursorHolds || startedAt - lastFullReadAt >= fullReadAfter ? "full" : "delta";
      try {
        const delta = await fetchLines(mode === "delta" ? stateRef.current?.revision : undefined);
        if (cancelled) return;
        failures = 0;
        show(mode, delta);
      } catch (error) {
        if (cancelled) return;
        // A poll failure is not worth surfacing over a running meeting: it does
        // not affect the capture or the final transcript, and a later read
        // makes up for it.
        console.error("Live transcript poll failed", error);
        failures += 1;
        if (mode === "full") relabelReadAfter = Math.min(2 * relabelReadAfter, LIVE_TRANSCRIPT_FULL_READ_INTERVAL_MS);
      }
      inFlight = false;
      endedAt = performance.now();
      tookMs = endedAt - startedAt;
      if (mode === "full") lastFullReadAt = endedAt;
      if (readAgain) void read();
      else scheduleNext();
    };

    refreshRef.current = () => {
      if (inFlight) readAgain = true;
      else void read();
    };
    // Shown again, the tab reads at once unless it has just done so.
    const onVisibilityChange = () => {
      if (!inFlight) scheduleNext();
    };

    void read();
    document.addEventListener("visibilitychange", onVisibilityChange);

    return () => {
      cancelled = true;
      refreshRef.current = null;
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisibilityChange);
    };
  }, [recordingId, enabled]);

  const applyLiveSpeakerNames = useCallback(
    (names: Record<string, string>) => {
      setLiveSpeakerNames((previous) => sameOrNext(previous, names));
      setLiveSpeakerSuggestions((previous) => sameOrNext(previous,
        Object.fromEntries(Object.entries(previous).filter(([label]) => !names[label]))));
    },
    [],
  );
  const applyLiveSpeakerSuggestions = useCallback(
    (suggestions: Record<string, string>) =>
      setLiveSpeakerSuggestions((previous) => sameOrNext(previous, suggestions)),
    [],
  );

  const applyLiveSpeakerMerges = useCallback(
    (merges: Record<string, string>) =>
      setLiveSpeakerMerges((previous) => sameOrNext(previous, merges)),
    [],
  );

  // A merge rewrites no line, so each read's lines are shown under the label
  // their speaker was merged into: one speaker in the lines, the panel and
  // the colours. Merging two speakers of the recording does rewrite their
  // lines, but not the lines that list one of them as talking over another
  // (`mergedSpeakers`). Each shown line is kept per source line until the
  // merges change: lines redraw by identity, and a poll must redraw only the
  // lines it changed, not every line under a merged label.
  const remapped = useMemo(
    () => ({
      merges: liveSpeakerMerges,
      overlaps: mergedSpeakers,
      lines: new WeakMap<TranscriptSegment, TranscriptSegment>(),
    }),
    [liveSpeakerMerges, mergedSpeakers],
  );
  const shown = useMemo(
    () => (remapped.merges === NO_NAMES && remapped.overlaps === NO_NAMES ? segments
      : segments.map((segment) => showMerged(segment, remapped))),
    [segments, remapped],
  );

  const refresh = useCallback(() => refreshRef.current?.(), []);
  return {
    segments: shown, speakers, hasLoaded, liveSpeakerNames, applyLiveSpeakerNames,
    liveSpeakerMerges, applyLiveSpeakerMerges, refresh, liveBehind,
    liveSpeakerSuggestions, liveSpeakerSuggestionSources, liveSpeakerSuggestionStarts,
    applyLiveSpeakerSuggestions,
  };
}

/** A line under the labels its speakers were merged into; the same object for the same line. */
function showMerged(
  segment: TranscriptSegment,
  { merges, overlaps, lines }: {
    merges: Readonly<Record<string, string>>;
    overlaps: Readonly<Record<string, string>>;
    lines: WeakMap<TranscriptSegment, TranscriptSegment>;
  },
): TranscriptSegment {
  const kept = lines.get(segment);
  if (kept) return kept;
  const speaker = merges[segment.speaker] ?? segment.speaker;
  const listed = segment.overlapping_speakers;
  const over = listed && [...new Set(listed
    .map((label) => overlaps[label] ?? label)
    .map((label) => merges[label] ?? label))].filter((label) => label !== speaker);
  const listChanges = !!over && (over.length !== listed.length || over.some((label, at) => label !== listed[at]));
  if (speaker === segment.speaker && !listChanges) return segment;
  const line = { ...segment, speaker, ...(listChanges ? { overlapping_speakers: over } : {}) };
  lines.set(segment, line);
  return line;
}
