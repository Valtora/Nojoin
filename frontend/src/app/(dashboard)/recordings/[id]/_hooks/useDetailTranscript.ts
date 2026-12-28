import { useState, useEffect, useRef, useMemo, useCallback, type Dispatch, type SetStateAction } from "react";

import { getTranscriptUtterances, updateTranscriptUtteranceText, updateTranscriptUtteranceSpeaker } from "@/lib/api";
import { useNotificationStore } from "@/lib/notificationStore";
import {
  buildSpeakerHistoryAssignment, diffTranscriptSegments, extendRollingSpeakerHistoryWithSegments,
  type RollingSpeakerCorrectionHistory, type TranscriptSegmentChange,
} from "@/lib/transcriptSegments";
import {
  applyTranscriptDelta, createLocalTranscriptState, flushDeferredTranscriptState, type LocalTranscriptState,
} from "@/lib/transcriptState";
import {
  RecordingStatus, type Recording, type RecordingSpeaker, type TranscriptSegment, type TranscriptUtteranceList,
} from "@/types";
import { useOnDepsChange } from "@/lib/useOnDepsChange";

import type { FirstTranscriptRead } from "./firstTranscriptRead";
import { isRecordingInFlight, shouldPollRecordingUpdates, type TranscriptHistoryItem } from "./recordingDetailUtils";
import { fullReadOvertaken, usableEditReply, type HeldTranscript, type TranscriptEditReply } from "./transcriptEdits";

/** Transcript state, edit deferral, history and polling for the detail editor. */
export function useDetailTranscript(
  recording: Recording | null,
  setRecording: Dispatch<SetStateAction<Recording | null>>,
  { authoritativeEmpty = false, inFlight = isRecordingInFlight(recording), retainedPublication = false, firstRead }:
    { authoritativeEmpty?: boolean; inFlight?: boolean; retainedPublication?: boolean;
      firstRead?: FirstTranscriptRead } = {},
) {
  const transcriptStateRef = useRef<LocalTranscriptState | null>(null);
  const acceptedSnapshotRecordingIdRef = useRef<string | null>(null);
  const { addNotification } = useNotificationStore();
  const isInFlightRecording = inFlight;
  const [readerGeneration, setReaderGeneration] = useState(0);
  // Keyed on the publication too: in the render where it changes, the
  // generation bump below has not applied yet.
  const [fullReadReady, setFullReadReady] = useState<{
    recordingId: string; generation: number; publicationPending: boolean;
  } | null>(null);
  const [firstReadFailed, setFirstReadFailed] = useState(false);
  const publicationPending = recording?.previous_publication_available === true;
  useOnDepsChange([recording?.id, isInFlightRecording, publicationPending], () => {
    setReaderGeneration((generation) => generation + 1);
    setFullReadReady(null);
    setFirstReadFailed(false);
  });
  // Undo/Redo State
  const [history, setHistory] = useState<TranscriptHistoryItem[]>([]);
  const [future, setFuture] = useState<TranscriptHistoryItem[]>([]);
  const [isUndoing, setIsUndoing] = useState(false);
  // The names given to live labels during capture, which a transcript still
  // made of live lines (processing, or processing failed) shows.
  const [liveSpeakerNames, setLiveSpeakerNames] = useState<{
    recordingId: string;
    names: Record<string, string>;
  } | null>(null);
  const [transcriptState, setTranscriptState] = useState<LocalTranscriptState | null>(
    null,
  );
  const [publicationSpeakers, setPublicationSpeakers] = useState<{
    recordingId: string; speakers: RecordingSpeaker[];
  } | null>(null);
  const [activeTranscriptEditId, setActiveTranscriptEditId] = useState<
    string | null
  >(null);
  const recordingRef = useRef(recording);
  const inFlightRef = useRef(isInFlightRecording);
  const activeEditRef = useRef(activeTranscriptEditId);
  // A read answers for the reader generation it was sent under, or not at all.
  const generationRef = useRef(readerGeneration);

  useEffect(() => {
    recordingRef.current = recording;
    inFlightRef.current = isInFlightRecording;
    activeEditRef.current = activeTranscriptEditId;
    generationRef.current = readerGeneration;
  }, [recording, isInFlightRecording, activeTranscriptEditId, readerGeneration]);

  const transcriptSegments = useMemo(
    () => {
      const segments = transcriptState?.recordingId === recording?.id
        ? transcriptState?.segments ?? []
        : recording?.transcript?.segments ?? [];
      return recording?.transcript?.settling_required
        ? segments.map((segment) => segment.settling_required ? segment : { ...segment, settling_required: true })
        : segments;
    },
    [recording?.id, recording?.transcript?.segments, recording?.transcript?.settling_required,
      transcriptState?.recordingId, transcriptState?.segments],
  );
  const deferredTranscriptUtteranceIds = useMemo(
    () => Object.keys(transcriptState?.deferredById || {}),
    [transcriptState?.deferredById],
  );

  useEffect(() => {
    transcriptStateRef.current = transcriptState;
  }, [transcriptState]);

  useEffect(() => {
    if (!recording) {
      return;
    }

    if (retainedPublication) {
      setPublicationSpeakers((previous) => previous?.recordingId === recording.id ? previous
        : { recordingId: recording.id, speakers: recording.speakers ?? [] });
    }
    setTranscriptState((prev) => {
      // A successful empty snapshot may have revision zero. Metadata remains
      // a fallback only until this recording's reader accepts a snapshot.
      if (prev && prev.recordingId === recording.id &&
        (prev.revision > 0 || acceptedSnapshotRecordingIdRef.current === recording.id || retainedPublication)) {
        transcriptStateRef.current = prev;
        return prev;
      }

      acceptedSnapshotRecordingIdRef.current = null;
      const nextState = createLocalTranscriptState(
        recording.id,
        isInFlightRecording ? [] : (recording.transcript?.segments || []),
        prev?.recordingId === recording.id ? prev.revision : 0,
        prev?.recordingId === recording.id ? prev.deferredById : {},
      );
      transcriptStateRef.current = nextState;
      return nextState;
    });
  }, [recording, isInFlightRecording, retainedPublication]);

  const pushTranscriptHistory = useCallback(
    (
      description: string,
      previousSegments: TranscriptSegment[],
      nextSegments: TranscriptSegment[],
      rollingSpeakerCorrection?: RollingSpeakerCorrectionHistory,
    ) => {
      const patches = diffTranscriptSegments(previousSegments, nextSegments);

      if (patches.length === 0) {
        return;
      }

      setHistory((prev) => [
        ...prev,
        { patches, description, rollingSpeakerCorrection },
      ]);
      setFuture([]);
    },
    [],
  );

  /** The transcript an edit sent now is made against, or null when its reply could not be added to it. */
  const heldTranscript = useCallback((): HeldTranscript | null => {
    const recordingId = recordingRef.current?.id;
    const held = transcriptStateRef.current;
    return recordingId && !inFlightRef.current && held?.recordingId === recordingId && held.revision > 0
      ? { recordingId, generation: generationRef.current, revision: held.revision, revisionAt: held.revisionAt }
      : null;
  }, []);

  // Brings the transcript up to date: from an edit's own reply when it can
  // stand in for the read, and from the server otherwise.
  const syncTranscriptState = useCallback(
    async (
      asked: "full" | "delta" = "delta",
      options: { deferActiveEdit?: boolean; edit?: TranscriptEditReply } = {},
    ) => {
      const recording = recordingRef.current;
      if (!recording || inFlightRef.current) {
        return null;
      }
      const generation = generationRef.current;
      const editReply = usableEditReply(options.edit, transcriptStateRef.current, generation);
      let transcriptDelta: TranscriptUtteranceList;
      let latestTranscriptState: LocalTranscriptState | null;
      let mode = asked;
      let overtaken: boolean;
      do {
        const heldWhenSent = transcriptStateRef.current;
        const afterRevision =
          mode === "delta" && heldWhenSent?.recordingId === recording.id
            ? heldWhenSent.revision
            : undefined;
        const early = mode === "full" && !editReply ? firstRead?.take(recording) : null;
        transcriptDelta = editReply || (early && await early) ||
          await getTranscriptUtterances(recording.id, afterRevision);
        if (generationRef.current !== generation || recordingRef.current?.id !== recording.id) return null;

        latestTranscriptState = transcriptStateRef.current;
        // The events the cursor counted are gone, as after a database restore,
        // so it no longer says what changed.
        const cursorLost = afterRevision !== undefined && !editReply &&
          transcriptDelta.after_revision_at !== heldWhenSent?.revisionAt;
        if (cursorLost) mode = "full";
        overtaken = cursorLost || (mode === "full" && !editReply &&
          fullReadOvertaken(transcriptDelta.revision, heldWhenSent, latestTranscriptState));
      } while (overtaken);
      if (
        (mode === "delta" || editReply) &&
        latestTranscriptState?.recordingId === recording.id &&
        transcriptDelta.revision < latestTranscriptState.revision
      ) {
        return {
          revision: latestTranscriptState.revision,
          segments: latestTranscriptState.segments,
          speakers: transcriptDelta.speakers,
        };
      }

      const previousSegments = latestTranscriptState?.segments || [];
      const nextState = applyTranscriptDelta({
        currentState: latestTranscriptState,
        recordingId: recording.id,
        // Only a handoff treats an empty utterance snapshot as authoritative;
        // direct opens retain the established legacy metadata fallback.
        fallbackSegments: authoritativeEmpty ? [] : recording.transcript?.segments || [],
        delta: transcriptDelta,
        mode: editReply ? "delta" : mode,
        activeEditUtteranceId:
          options.deferActiveEdit === false ? null : activeEditRef.current,
      });
      const nextSegments = nextState.segments;
      acceptedSnapshotRecordingIdRef.current = recording.id;
      transcriptStateRef.current = nextState;
      setTranscriptState(nextState);
      setPublicationSpeakers({ recordingId: recording.id, speakers: transcriptDelta.speakers });
      const liveNames = transcriptDelta.live_speaker_names ?? {};
      setLiveSpeakerNames((current) =>
        current?.recordingId === recording.id &&
        JSON.stringify(current.names) === JSON.stringify(liveNames)
          ? current
          : { recordingId: recording.id, names: liveNames },
      );

      if (mode === "delta" && nextSegments.length > 0) {
        setHistory((currentHistory) =>
          extendRollingSpeakerHistoryWithSegments(
            currentHistory,
            previousSegments,
            nextSegments,
          ),
        );
      }

      setRecording((prev) => {
        if (!prev || prev.id !== recording.id) {
          return prev;
        }

        // Up to date with the edit, so the next check need not read the
        // transcript again for it. A counter that had moved before the edit
        // stands for a change made elsewhere, which that check still reads.
        const caughtUp = editReply && options.edit?.complete && prev.transcript &&
          prev.transcript.change_sequence === editReply.previous_change_sequence;
        return {
          ...prev,
          speakers: transcriptDelta.speakers,
          ...(caughtUp
            ? { transcript: { ...prev.transcript, change_sequence: editReply.change_sequence } }
            : {}),
        } as Recording;
      });

      if (mode === "full" && !editReply) {
        setFullReadReady({ recordingId: recording.id, generation,
          publicationPending: recording.previous_publication_available === true });
      }

      return {
        revision: transcriptDelta.revision,
        segments: nextSegments,
        speakers: transcriptDelta.speakers,
      };
    },
    [setRecording, authoritativeEmpty, firstRead],
  );

  useEffect(() => {
    if (activeTranscriptEditId !== null) {
      return;
    }

    setTranscriptState((prev) => {
      if (!prev || Object.keys(prev.deferredById).length === 0) {
        return prev;
      }

      return flushDeferredTranscriptState(prev);
    });
  }, [activeTranscriptEditId]);

  useEffect(() => {
    if (!recording?.id || isInFlightRecording) {
      return;
    }

    syncTranscriptState("full").catch((e) => {
      console.error("Failed to load transcript utterances:", e);
      setFirstReadFailed(true);
    });
    // syncTranscriptState intentionally runs once per recording load; later
    // delta polling and explicit mutation refreshes keep this state current.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [recording?.id, isInFlightRecording, publicationPending]);

  useEffect(() => {
    if (!recording || isInFlightRecording || retainedPublication || !shouldPollRecordingUpdates(recording)) {
      return;
    }

    const pollIntervalMs =
      recording.status === RecordingStatus.UPLOADING || recording.status === RecordingStatus.PAUSED
        ? 1000
        : 3000;

    const interval = setInterval(() => {
      syncTranscriptState("delta").catch((e) => {
        console.error("Transcript polling failed", e);
      });
    }, pollIntervalMs);

    return () => clearInterval(interval);
  }, [isInFlightRecording, recording, retainedPublication, syncTranscriptState]);

  // History Management
  const applyTranscriptHistory = useCallback(
    async (patches: TranscriptSegmentChange[], direction: "undo" | "redo") => {
      if (!recording) {
        return;
      }

      // Each line is changed from what the page showed when the step began, so
      // one changed elsewhere since is refused rather than overwritten.
      const shown = transcriptStateRef.current?.segments;
      let upToDate = true;
      for (const patch of patches) {
        const targetSegment = direction === "undo" ? patch.before : patch.after;
        if (!targetSegment.id) {
          continue;
        }

        const currentSegment = shown?.find(
          (segment) => segment.id === targetSegment.id,
        );
        if (!currentSegment) {
          continue;
        }

        if (
          patch.changedFields.includes("text") &&
          currentSegment.text !== targetSegment.text
        ) {
          const held = heldTranscript();
          const reply = await updateTranscriptUtteranceText(
            recording.id,
            targetSegment.id,
            targetSegment.text,
            currentSegment.revision,
            held?.revision,
          );
          const edit = { held, reply, complete: true };
          upToDate = upToDate && usableEditReply(edit, transcriptStateRef.current, generationRef.current) !== null;
          if (upToDate) await syncTranscriptState("full", { edit });
        }

        if (
          patch.changedFields.includes("speaker") &&
          currentSegment.speaker !== targetSegment.speaker
        ) {
          await updateTranscriptUtteranceSpeaker(
            recording.id,
            targetSegment.id,
            buildSpeakerHistoryAssignment(targetSegment),
          );
          upToDate = false;
        }
      }
      if (!upToDate) await syncTranscriptState("full");
    },
    [recording, heldTranscript, syncTranscriptState],
  );

  const handleUndo = async () => {
    if (history.length === 0 || !recording || isUndoing) return;

    const previousState = history[history.length - 1];

    setIsUndoing(true);
    try {
      await applyTranscriptHistory(previousState.patches, "undo");
      setHistory((prev) => prev.slice(0, -1));
      setFuture((prev) => [previousState, ...prev]);

    } catch (e: unknown) {
      console.error("Undo failed", e);
      await syncTranscriptState("full").catch(() => undefined);
      addNotification({ type: "error", message: "Undo failed." });
    } finally {
      setIsUndoing(false);
    }
  };

  const handleRedo = async () => {
    if (future.length === 0 || !recording || isUndoing) return;

    const nextState = future[0];

    setIsUndoing(true);
    try {
      await applyTranscriptHistory(nextState.patches, "redo");
      setFuture((prev) => prev.slice(1));
      setHistory((prev) => [...prev, nextState]);

    } catch (e: unknown) {
      console.error("Redo failed", e);
      await syncTranscriptState("full").catch(() => undefined);
      addNotification({ type: "error", message: "Redo failed." });
    } finally {
      setIsUndoing(false);
    }
  };

  const isSettledTranscriptReady = !isInFlightRecording &&
    fullReadReady?.recordingId === recording?.id && fullReadReady?.generation === readerGeneration &&
    fullReadReady.publicationPending === publicationPending;

  return {
    transcriptStateRef, setTranscriptState, transcriptSegments, deferredTranscriptUtteranceIds,
    liveSpeakerNames, history, future, isUndoing, heldTranscript, syncTranscriptState, pushTranscriptHistory,
    publicationSpeakers: publicationSpeakers && publicationSpeakers.recordingId === recording?.id
      ? publicationSpeakers.speakers : undefined,
    setActiveTranscriptEditId, handleUndo, handleRedo,
    isSettledTranscriptReady,
    // The recording's read says there are lines, and none could be read yet.
    needsAnotherFirstRead: firstReadFailed && !isSettledTranscriptReady && recording?.transcript?.has_lines === true,
  };
}
