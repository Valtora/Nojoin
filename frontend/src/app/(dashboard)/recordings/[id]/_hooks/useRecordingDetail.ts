import { useState, useEffect, useRef, useMemo, useCallback } from "react";
import { useRouter } from "next/navigation";

import {
  getSettings,
  updateSettings,
  updateSpeaker,
  updateTranscriptSegmentSpeaker,
  updateTranscriptUtteranceSpeaker,
  updateTranscriptSegmentText,
  updateTranscriptUtteranceText,
  findAndReplace,
  getGlobalSpeakers,
  getSpeakerCandidates,
  updateSpeakerColor,
  updateNotes,
  isNotesBusy,
  notesConflictOf,
  updateMeetingEdgeFocus,
  exportContent,
  type ExportSelection,
} from "@/lib/api";
import {
  clampMeetingEdgeContextLevel,
  DEFAULT_MEETING_EDGE_CONTEXT_LEVEL,
} from "@/lib/meetingEdgeContext";
import { getErrorDetail, getErrorStatus, isAbortError } from "@/lib/errors";
import { NOTES_FAILED_FOR_VIEWERS, notesErrorDetail } from "@/lib/transcriptErrors";
import { canEditRecording, ownsRecording } from "@/lib/sharing/access";
import {
  RECORDING_UPDATED_EVENT,
  dispatchRecordingRenamed,
  recordingRenameOf,
  subscribeRecordingRemoved,
} from "@/lib/recordingEvents";
import {
  Recording,
  TranscriptSegment,
  GlobalSpeaker,
  RecordingSpeaker,
  TranscriptSpeakerAssignment,
  NotesLifecycle,
} from "@/types";
import { useNotificationStore } from "@/lib/notificationStore";
import type { NotesConflictChoice, NotesSaveOutcome } from "@/lib/notesSave";
import { useSessionStore } from "@/lib/session";
import { libraryVoiceprintNotices } from "@/lib/libraryVoiceprint";
import { useNavigationStore } from "@/lib/store";
import {
  buildMeetingSpeakerColors,
  buildGlobalSpeakerById,
  buildRecordingSpeakerDisplayMap,
  getRecordingSpeakerDisplayName,
  getResolvedGlobalSpeakerId,
} from "@/lib/recordingSpeakerUtils";
import {
  buildRollingSpeakerCorrectionHistory,
  sortTranscriptSegments,
} from "@/lib/transcriptSegments";
import { useDragSelectionLock } from "@/lib/useDragSelectionLock";
import { useOnDepsChange } from "@/lib/useOnDepsChange";
import { AudioClock } from "@/lib/notes/audioClock";
import { isLiveCaptureInProgress } from "@/lib/liveCapture";
import { useNoteEdits } from "@/lib/notes/useNoteEdits";
import { useRecordingNotes } from "@/lib/notes/useNoteOutbox";
import { useViewportDensity } from "@/components/ViewportDensityProvider";
import { useRecordingActions } from "@/components/recordings/_hooks/useRecordingActions";
import { pauseAudioPlayback, seekAudioPlayback } from "@/components/useAudioPlayback";

import {
  cloneTranscriptSegments,
  hasInFlightPlayback,
  hasPolledRecordingChanged,
  isAudioUnavailable,
  isRecordingInFlight,
  keepTranscriptCounter,
  noteFilesBeingRead,
  pollFailureMeansRemoved,
  recordingPollIntervalMs,
  shouldPollRecordingUpdates,
} from "./recordingDetailUtils";
import { useLiveAiNotices } from "./useLiveAiNotices";
import { useRecordingNotFound } from "./useRecordingNotFound";
import { useRecordingPanel } from "./useRecordingPanel";
import { useRecordingTranscript } from "./useRecordingTranscript";
import { useWaitingNotesSave } from "./useWaitingNotesSave";
import { createRecordingMetadataReader } from "./recordingMetadataReader";

interface UseRecordingDetailParams {
  params: Promise<{ id: string }>;
  capture?: { ownedRecordingId: string | null; status: string };
}

// A finished page still notices changes made from another tab or device: a
// capture started, a reprocess, or a transcript edit. Each check is a 304
// until the status or the transcript change counter moves.
export const IDLE_RECORDING_POLL_INTERVAL_MS = 15_000;

/**
 * Owns the entire data-orchestration, live-state, transcript, notes and action
 * logic for the recording detail page, so the page component itself stays
 * focused on rendering.
 */
export function useRecordingDetail({ params, capture }: UseRecordingDetailParams) {
  const [recording, setRecording] = useState<Recording | null>(null);
  // For a read that returns after the recording on screen has changed.
  const recordingRef = useRef(recording);
  // The revision of the notes this tab last read or saved, sent as the base of
  // the next save (saveNotes). Saves queue on the chain so they run in order.
  const notesRevisionRef = useRef<string | undefined>(undefined);
  const notesSaveChainRef = useRef<Promise<unknown>>(Promise.resolve());
  // How many of this tab's saves are queued or running, and the revision the
  // last of them left (saveNotes).
  const notesSavesQueuedRef = useRef(0);
  const notesOwnRevisionRef = useRef<string | undefined>(undefined);
  const loadedNotesRevision = recording?.transcript?.notes_revision;
  useEffect(() => {
    notesRevisionRef.current = loadedNotesRevision;
  }, [loadedNotesRevision]);
  useEffect(() => {
    recordingRef.current = recording;
  }, [recording]);
  // Fed every read of the recording, changed or not: `recording` ignores
  // `live_audio_ms`, which changes on every poll.
  const [audioClock] = useState(() => new AudioClock());
  const metadataReader = useMemo(() => createRecordingMetadataReader(audioClock, params), [audioClock, params]);
  useEffect(() => {
    metadataReader.activate();
    return () => metadataReader.cancel();
  }, [metadataReader]);
  // Fetched when `timeline_notes_list_signature` changes; null while loading.
  // The note box's outbox is kept per recording, here and in every view.
  const timelineNotes = useRecordingNotes(
    recording,
    recording ? shouldPollRecordingUpdates(recording) : false,
  );
  // Edits and deletes of saved notes, shared by the transcript and Your notes.
  const noteEdits = useNoteEdits(recording?.id ?? null);
  // A note's file switched on keeps the recording polled until it is read.
  const filesBeingRead = noteFilesBeingRead(timelineNotes);
  const [globalSpeakers, setGlobalSpeakers] = useState<GlobalSpeaker[]>([]);
  // Unknown until settings answer, so an installation with it off never flashes its tab.
  const [meetingEdgeEnabled, setMeetingEdgeEnabled] = useState<boolean | null>(null);
  const [meetingEdgeContextLevel, setMeetingEdgeContextLevel] = useState(
    DEFAULT_MEETING_EDGE_CONTEXT_LEVEL,
  );
  const [loading, setLoading] = useState(true);
  useOnDepsChange([params], () => {
    setRecording(null);
    setLoading(true);
  });
  const router = useRouter();
  const audioRef = useRef<HTMLAudioElement>(null);
  const { addNotification } = useNotificationStore();
  const recordingActions = useRecordingActions();
  const { generateNotes: generateNotesAction, cancelNotes: cancelNotesAction } = recordingActions;
  const {
    chatPanelHeight, setChatPanelHeight, activePanel: rememberedPanel, setActivePanel: rememberPanel,
  } = useNavigationStore();

  // Player State
  const [currentTime, setCurrentTime] = useState(0);
  const [stopTime, setStopTime] = useState<number | null>(null);
  const [isPlaying, setIsPlaying] = useState(false);

  // Title Editing State
  const [isEditingTitle, setIsEditingTitle] = useState(false);
  const [titleValue, setTitleValue] = useState("");
  // Read wherever a newer name arrives, so the field keeps what is being
  // typed. A ref, so opening or closing the field reads nothing again.
  const isEditingTitleRef = useRef(isEditingTitle);
  useEffect(() => {
    isEditingTitleRef.current = isEditingTitle;
  }, [isEditingTitle]);
  // Numbers the title saves, so a late answer to an earlier one cannot undo a later one.
  const titleSaveRef = useRef(0);

  // Speaker Colors State
  const [speakerColors, setSpeakerColors] = useState<Record<string, string>>(
    {},
  );

  const [isGeneratingNotes, setIsGeneratingNotes] = useState(false);
  const notesMutation = useRef(0);

  // Export Modal State
  const [showExportModal, setShowExportModal] = useState(false);


  // Mobile State. `isMobile` comes from the shared viewport provider, the single
  // source of truth for the 1024px boundary.
  const [isMobileChatOpen, setIsMobileChatOpen] = useState(false);
  const [isMobileHeaderActionsOpen, setIsMobileHeaderActionsOpen] = useState(false);
  const [isPanelResizing, setIsPanelResizing] = useState(false);
  const { isCompact, isMobile } = useViewportDensity();
  useDragSelectionLock(isPanelResizing);

  // Notes History (separate from transcript history, can include null values)
  const [notesHistory, setNotesHistory] = useState<(string | null)[]>([]);
  const [notesFuture, setNotesFuture] = useState<(string | null)[]>([]);
  // The notes error already showing when a recording opens is not news: only a
  // change after that raises a toast. Keyed by recording so each one primes.
  const lastNotesErrorRef = useRef<{ recordingId: string; error: string | null } | null>(null);
  // When the page first saw the audio as unavailable. It bounds how long the
  // page keeps re-checking for it.
  const audioUnavailableSinceRef = useRef<number | null>(null);
  const idleEtagRef = useRef<string | null>(null);
  const isInFlightRecording = isRecordingInFlight(recording);
  const notesRunUnderWay =
    isInFlightRecording || isGeneratingNotes || recording?.transcript?.notes_status === "generating";
  const waitingNotesSave = useWaitingNotesSave(notesRunUnderWay);
  const { waitingNotes } = waitingNotesSave;
  // The newest text typed in the notes editor and sent, with the revision it
  // was typed into, and how many were sent.
  const typedNotesRef = useRef({ notes: "", base: (): string | undefined => undefined });
  const typedSavesRef = useRef(0);
  // Only this tab's runtime, a failed stop's included, keeps a recording in
  // flight here ahead of the server. A stored ID outlives a reload after which
  // another device may have finished the recording, and a recovery offer alone
  // has nothing to play back from either.
  const localCaptureActive = !!recording && capture?.ownedRecordingId === recording.id &&
    (capture.status === "recording" || capture.status === "paused" || capture.status === "finalizing");
  const { activePanel, setActivePanel } = useRecordingPanel(
    recording?.id ?? null,
    !!recording && (isLiveCaptureInProgress(recording) || localCaptureActive),
    rememberedPanel,
    rememberPanel,
    isMobile,
  );
  const canPlayback = !!recording && !localCaptureActive &&
    (!isInFlightRecording || hasInFlightPlayback(recording));
  const canExport = !!recording && !isInFlightRecording && !localCaptureActive;
  const {
    transcriptStateRef, setTranscriptState, transcriptSegments, deferredTranscriptUtteranceIds,
    transcriptSpeakerNames, transcriptSpeakers, liveTranscript, usesInFlightTranscript, transcriptIsAuthoritative,
    hasRetainedPublication,
    history, future, isUndoing, syncTranscriptState, pushTranscriptHistory,
    setActiveTranscriptEditId, handleUndo, handleRedo,
  } = useRecordingTranscript(recording, setRecording, localCaptureActive);
  const { refresh: refreshInFlightTranscript } = liveTranscript;
  const compactChatPanelHeight = isCompact
    ? Math.min(chatPanelHeight, 42)
    : chatPanelHeight;
  const navigateToRecordings = useCallback(() => {
    router.push("/recordings");
  }, [router]);
  const recordingNotFound = useRecordingNotFound(addNotification, navigateToRecordings);

  const globalSpeakerById = useMemo(
    () => buildGlobalSpeakerById(globalSpeakers),
    [globalSpeakers],
  );

  const getSpeakerDisplayName = useCallback(
    (speaker: RecordingSpeaker | undefined) => {
      if (!speaker) {
        return "";
      }

      return getRecordingSpeakerDisplayName(speaker, globalSpeakerById);
    },
    [globalSpeakerById],
  );

  const fetchRecording = useCallback(async () => {
    let id: string | null = null;
    try {
      ({ id } = await params);
      const speakersAndSettings = Promise.all([getGlobalSpeakers().catch(() => []), getSettings().catch(() => null)]);
      const recData = await metadataReader.read(id);
      if (!recData || !metadataReader.isCurrent(recData)) return null;
      recordingNotFound.loaded(id);
      recordingNotFound.found();
      setRecording(recData);
      // Someone the meeting is shared with picks from the owner's people in
      // it, not from their own library.
      const speakerChoices = ownsRecording(recData)
        ? speakersAndSettings.then(([gsData]) => gsData)
        : getSpeakerCandidates(recData.id).catch(() => []);
      void Promise.all([speakerChoices, speakersAndSettings]).then(([gsData, [, settingsData]]) => {
        if (!metadataReader.isActive()) return;
        setGlobalSpeakers(gsData);
        // Settings that cannot load leave Meeting Edge on.
        setMeetingEdgeEnabled(settingsData?.enable_meeting_edge !== false);
        if (settingsData) {
          setMeetingEdgeContextLevel(clampMeetingEdgeContextLevel(settingsData.meeting_edge_context_level));
        }
      });
      if (!isEditingTitleRef.current) {
        setTitleValue(recData.name);
      }
      return recData;

        } catch (e: unknown) {
      if (!metadataReader.isActive()) return null;
      console.error("Failed to fetch recording:", e);
      // A refresh of the recording on screen answered 404: checked as a
      // poll's is, so another account's sign-in doesn't send the page away.
      if (id !== null && recordingNotFound.isLoaded(id) && getErrorStatus(e) === 404) {
        if (!useSessionStore.getState().signInRequired) await recordingNotFound.notFound(id);
        return null;
      }
      addNotification({
        type: "error",
        message: "Failed to load recording.",
      });
      router.push("/recordings");
      return null;
    } finally {
      if (metadataReader.isActive()) setLoading(false);
    }
  }, [addNotification, metadataReader, params, router, recordingNotFound]);

  const refreshRecordingView = useCallback(async () => {
    const shown = recordingRef.current;
    const refreshedRecording = await fetchRecording();

    if (!refreshedRecording?.id || (isRecordingInFlight(refreshedRecording) && !hasRetainedPublication)) {
      if (refreshedRecording?.id) refreshInFlightTranscript();
      return;
    }

    await syncTranscriptState("full").catch((e) => {
      console.error("Failed to refresh transcript state:", e);
      // Not caught up, so the next poll loads it.
      if (!metadataReader.isCurrent(refreshedRecording)) return;
      setRecording((current) => current && keepTranscriptCounter(current, shown));
    });
  }, [fetchRecording, syncTranscriptState, refreshInFlightTranscript, hasRetainedPublication, metadataReader]);

  // Stores a fresh read of the recording, taking its transcript change counter
  // only once the transcript has caught up with it, as the idle poll does. A
  // moved counter loads the transcript first when `loadTranscript` is set;
  // otherwise, or when that load fails, the read keeps the page's counter and
  // the next poll loads the change rather than take it as seen.
  const storeRecordingRead = useCallback(async (updated: Recording, loadTranscript: boolean) => {
    if (!metadataReader.isCurrent(updated)) return;
    const shown = recordingRef.current;
    const transcriptMoved = shown?.id === updated.id &&
      updated.transcript?.change_sequence !== shown.transcript?.change_sequence;
    // In flight, the live feed shows the transcript and reads it itself.
    if (!transcriptMoved || (isRecordingInFlight(updated) && !hasRetainedPublication)) {
      setRecording(updated);
      return;
    }
    if (loadTranscript) {
      try {
        await syncTranscriptState("full");
        if (!metadataReader.isCurrent(updated)) return;
        setRecording(updated);
        return;
      } catch (e: unknown) {
        console.error("Failed to refresh transcript state:", e);
      }
    }
    if (!metadataReader.isCurrent(updated)) return;
    setRecording((current) => keepTranscriptCounter(updated, current));
  }, [hasRetainedPublication, syncTranscriptState, metadataReader]);

  // Tags and the calendar link change the recording but not its transcript,
  // so after them the transcript is read only if it changed elsewhere.
  const refreshRecordingMetadata = useCallback(async () => {
    try {
      const { id } = await params;
      const updated = await metadataReader.read(id);
      if (!updated) return;
      await storeRecordingRead(updated, true);
      if (!metadataReader.isCurrent(updated)) return;
      if (!isEditingTitleRef.current) setTitleValue(updated.name);
    } catch (e: unknown) {
      console.error("Failed to refresh recording:", e);
    }
  }, [metadataReader, params, storeRecordingRead]);

  useEffect(() => {
    fetchRecording();
  }, [fetchRecording]);

  useEffect(() => {
    if (!isMobile) {
      setIsMobileHeaderActionsOpen(false);
    }
  }, [isMobile]);

  // Meeting Edge shows while it is switched on, and afterwards wherever it left guidance.
  const showMeetingEdge = meetingEdgeEnabled === true || Boolean(recording?.transcript?.meeting_edge_payload);

  // The "speakers", "my-notes", "captures" and "meeting-edge" panels exist only on mobile,
  // where they have tabs; desktop shows them in the side column. Leaving
  // mobile while one is active, or a remembered Meeting Edge panel that is not
  // shown, would blank the main content, so fall back to the transcript.
  useEffect(() => {
    if (
      (!isMobile &&
        ["speakers", "my-notes", "captures", "meeting-edge"].includes(activePanel)) ||
      (meetingEdgeEnabled !== null && !showMeetingEdge && activePanel === "meeting-edge")
    ) {
      setActivePanel("transcript");
    }
  }, [isMobile, activePanel, setActivePanel, showMeetingEdge, meetingEdgeEnabled]);

  useEffect(() => {
    if (!recording) return;

    if (!isAudioUnavailable(recording)) {
      audioUnavailableSinceRef.current = null;
    } else if (audioUnavailableSinceRef.current === null) {
      audioUnavailableSinceRef.current = Date.now();
    }
    const currentPollIntervalMs = () =>
      recordingPollIntervalMs(
        recording,
        audioUnavailableSinceRef.current === null
          ? 0
          : Date.now() - audioUnavailableSinceRef.current,
        filesBeingRead,
      );

    const idle = currentPollIntervalMs() === null;
    const pollIntervalMs = idle
      ? isAudioUnavailable(recording) ? null : IDLE_RECORDING_POLL_INTERVAL_MS
      : currentPollIntervalMs();
    if (pollIntervalMs === null) {
      return;
    }

    const interval = setInterval(async () => {
      if (!idle && currentPollIntervalMs() === null) {
        clearInterval(interval);
        return;
      }
      try {
        const { id } = await params;
        let polled: { recording: Recording; etag: string | null } | null;
        if (idle) {
          polled = await metadataReader.readIfChanged(id, idleEtagRef.current);
        } else {
          const read = await metadataReader.read(id);
          polled = read && { recording: read, etag: idleEtagRef.current };
        }
        recordingNotFound.found();
        if (!polled) return;
        const data = polled.recording;

        // A recording that changes by itself has its transcript polled as
        // well. Any other, a note's file being read included, loads it here.
        const transcriptMoved = !shouldPollRecordingUpdates(recording) &&
          data.transcript?.change_sequence !== recording.transcript?.change_sequence;
        // Taken as seen only once the transcript has caught up: a failed read
        // keeps the old ETag and counter, so the next check tries again.
        if (transcriptMoved) await syncTranscriptState("full");
        if (!metadataReader.isCurrent(data)) return;
        idleEtagRef.current = polled.etag;
        if (transcriptMoved || hasPolledRecordingChanged(recording, data)) {
          setRecording(data);
          if (!isEditingTitleRef.current) setTitleValue(data.name);
        }

            } catch (e: unknown) {
        if (!metadataReader.isActive()) return;
        console.error("Polling failed", e);
        if (
          !pollFailureMeansRemoved(
            getErrorStatus(e),
            !useSessionStore.getState().signInRequired,
          )
        ) {
          return;
        }
        const { id } = await params;
        await recordingNotFound.notFound(id);
      }
    }, pollIntervalMs);

    return () => clearInterval(interval);
  }, [params, recording, audioClock, metadataReader, recordingNotFound, filesBeingRead,
    syncTranscriptState]);

  // Updates announced for this recording, by this page or elsewhere: a rename
  // (this page's title, the rail's menu) is applied as it is, and anything
  // else, such as a retry or a speaker inference, reads the recording again.
  useEffect(() => {
    const handleUpdate = (event: Event) => {
      if (!recording) return;
      const rename = recordingRenameOf(event);
      if (rename) {
        if (rename.id !== recording.id) return;
        setRecording((prev) =>
          prev && prev.id === rename.id && prev.name !== rename.name ? { ...prev, name: rename.name } : prev,
        );
        if (!isEditingTitleRef.current) setTitleValue(rename.name);
      } else if ((event as CustomEvent<{ id?: string } | null>).detail?.id === recording.id) {
        refreshRecordingView().catch(console.error);
      }
    };

    window.addEventListener(RECORDING_UPDATED_EVENT, handleUpdate);
    return () => window.removeEventListener(RECORDING_UPDATED_EVENT, handleUpdate);
  }, [recording, refreshRecordingView]);

  // Discarding the open recording deletes it, so this page has nothing left to
  // show. Leaving centrally means every discard surface gets the redirect.
  useEffect(
    () =>
      subscribeRecordingRemoved((removedId) => {
        if (recording && removedId === recording.id) {
          navigateToRecordings();
        }
      }),
    [navigateToRecordings, recording],
  );

  // Initialize speaker colors
  useEffect(() => {
    if (!recording) return;

    setSpeakerColors(
      buildMeetingSpeakerColors({
        segments: transcriptSegments,
        speakers: recording.speakers,
        existingColors: speakerColors,
      }),
    );
    // speakerColors is read so existing assignments survive, and it is what
    // this effect writes: listing it would re-run the effect after every write.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [recording, transcriptSegments]);

  useEffect(() => {
    if (!recording) return;
    let notesError: string | null = null;
    if (recording.transcript?.notes_status === "error") {
      notesError = canEditRecording(recording)
        ? notesErrorDetail(recording.transcript) ||
          "Meeting notes could not be generated. Configure an AI provider and model in Settings, then try again."
        : NOTES_FAILED_FOR_VIEWERS;
    }

    const last = lastNotesErrorRef.current;
    lastNotesErrorRef.current = { recordingId: recording.id, error: notesError };
    if (!last || last.recordingId !== recording.id) return;
    if (notesError && notesError !== last.error) {
      addNotification({ type: "error", message: notesError });
    }
  }, [addNotification, recording]);

  // A live AI provider failing during capture: one toast per notice (#994).
  // Meeting Edge's own state is the line in its panel.
  useLiveAiNotices(recording);

  // Player Handlers
  const handleTimeUpdate = () => {
    if (audioRef.current) {
      const current = audioRef.current.currentTime;
      setCurrentTime(current);

      if (stopTime !== null && current >= stopTime) {
        pauseAudioPlayback(audioRef.current);
        setStopTime(null);
      }
    }
  };

  const handlePlaySegment = async (start: number, end?: number) => {
    if (audioRef.current) {
      try {
        // Optimistic update for instant UI response (scrolling)
        setCurrentTime(start);

        // Pause first to interrupt any pending play requests
        pauseAudioPlayback(audioRef.current);

        seekAudioPlayback(audioRef.current, start);
        if (end) setStopTime(end);
        else setStopTime(null);

        await audioRef.current.play();

            } catch (err: unknown) {
        // Ignore AbortError which happens when play() is interrupted by another play() or pause()
        if (!isAbortError(err)) {
          console.error("Playback failed:", err);
        }
      }
    }
  };

  const handlePause = () => {
    if (audioRef.current) {
      pauseAudioPlayback(audioRef.current);
    }
  };

  const handleResume = () => {
    if (audioRef.current) {
      audioRef.current.play();
    }
  };

  // Transcript Handlers
  const handleRenameSpeaker = async (label: string, newName: string): Promise<boolean> => {
    if (!recording) return false;
    let accepted = false;
    try {
      const renamed = await updateSpeaker(recording.id, label, newName);
      accepted = true;
      const updated = await metadataReader.read(recording.id);
      if (!updated) return true;
      // The read's change counter is taken only once the transcript has
      // caught up, so after a failed load the next poll tries again.
      await syncTranscriptState("full").catch((e: unknown) => {
        if (metadataReader.isCurrent(updated)) {
          setRecording((current) => keepTranscriptCounter(updated, current));
        }
        throw e;
      });
      if (!metadataReader.isCurrent(updated)) return true;
      setRecording(updated);
      for (const message of libraryVoiceprintNotices(renamed)) {
        addNotification({ type: "info", message });
      }
      return true;
    } catch (error: unknown) {
      console.error("Failed to rename speaker:", error);
      addNotification({
        type: accepted ? "warning" : "error",
        message: accepted ? "Speaker renamed, but the recording could not be refreshed."
          : getErrorDetail(error) ?? "Failed to rename speaker. Please try again.",
      });
      return accepted;
    }
  };

  const handleUpdateSegmentSpeaker = async (
    segment: TranscriptSegment,
    assignment: TranscriptSpeakerAssignment,
  ): Promise<boolean> => {
    if (!recording) return false;

    const previousSegments = cloneTranscriptSegments(transcriptSegments);

    const nextAssignment = {
      ...assignment,
      name: assignment.name.trim(),
      scope: assignment.scope || "speaker_everywhere_in_recording",
    };

    if (!nextAssignment.name) {
      return false;
    }

    const currentSpeaker = recording.speakers?.find(
      (speaker) => speaker.diarization_label === segment.speaker,
    );
    const currentGlobalSpeakerId = currentSpeaker
      ? getResolvedGlobalSpeakerId(currentSpeaker)
      : undefined;
    const currentSpeakerName = currentSpeaker
      ? getSpeakerDisplayName(currentSpeaker)
      : segment.speaker;

    const isSameSelection =
      nextAssignment.diarizationLabel === segment.speaker ||
      (nextAssignment.globalSpeakerId !== undefined &&
        nextAssignment.globalSpeakerId === currentGlobalSpeakerId) ||
      (nextAssignment.diarizationLabel === undefined &&
        nextAssignment.globalSpeakerId === undefined &&
        nextAssignment.name === currentSpeakerName);

    if (isSameSelection) {
      return true;
    }

    let accepted = false;
    try {
      if (segment.id) {
        await updateTranscriptUtteranceSpeaker(
          recording.id,
          segment.id,
          nextAssignment,
          segment.revision,
        );
        accepted = true;
        const syncResult = await syncTranscriptState("delta", {
          deferActiveEdit: false,
        });
        if (syncResult?.segments) {
          const updatedSegment = syncResult.segments.find(
            (nextSegment) => nextSegment.id === segment.id,
          );
          pushTranscriptHistory(
            `Change speaker ${segment.id}`,
            previousSegments,
            syncResult.segments,
            nextAssignment.scope === "speaker_everywhere_in_recording"
              ? buildRollingSpeakerCorrectionHistory({
                  previousSegments,
                  sourceSegment: segment,
                  updatedSegment,
                })
              : undefined,
          );
        }
      } else {
        const segmentIndex = transcriptSegments.indexOf(segment);
        if (segmentIndex === -1) {
          return false;
        }

        await updateTranscriptSegmentSpeaker(
          recording.id,
          segmentIndex,
          nextAssignment,
        );
        accepted = true;
        const updated = await metadataReader.read(recording.id);
        if (!updated || !metadataReader.isCurrent(updated)) return true;
        setRecording(updated);
        const nextSegments = sortTranscriptSegments(updated.transcript?.segments || []);
        setTranscriptState({
          recordingId: updated.id,
          revision:
            transcriptStateRef.current?.recordingId === updated.id
              ? transcriptStateRef.current.revision
              : 0,
          segments: nextSegments,
          deferredById: {},
        });
        pushTranscriptHistory(
          `Change speaker ${segmentIndex}`,
          previousSegments,
          nextSegments,
        );
      }
      return true;
    } catch (error: unknown) {
      console.error("Failed to update segment speaker:", error);
      addNotification({
        type: accepted ? "warning" : "error",
        message: accepted ? "Speaker changed, but the transcript could not be refreshed."
          : getErrorDetail(error) ?? "Failed to update segment speaker. Please try again.",
      });
      return accepted;
    }
  };

  const handleUpdateSegmentText = async (
    segment: TranscriptSegment,
    text: string,
  ): Promise<boolean> => {
    if (!recording) return false;

    const previousSegments = cloneTranscriptSegments(transcriptSegments);

    let accepted = false;
    try {
      if (segment.id) {
        await updateTranscriptUtteranceText(
          recording.id,
          segment.id,
          text,
          segment.revision,
        );
        accepted = true;
        const syncResult = await syncTranscriptState("delta", {
          deferActiveEdit: false,
        });
        if (syncResult?.segments) {
          // The undo step holds this line alone. The sync can bring other
          // changes with it, such as a save or Replace All running beside
          // this one, and undoing this edit must not revert those.
          pushTranscriptHistory(
            `Edit text ${segment.id}`,
            previousSegments.filter((previous) => previous.id === segment.id),
            syncResult.segments,
          );
        }
        return true;
      }

      const segmentIndex = transcriptSegments.indexOf(segment);
      if (segmentIndex === -1) {
        return false;
      }

      await updateTranscriptSegmentText(recording.id, segmentIndex, text);
      accepted = true;
      const updated = await metadataReader.read(recording.id);
      if (!updated || !metadataReader.isCurrent(updated)) return true;
      setRecording(updated);
      const nextSegments = sortTranscriptSegments(updated.transcript?.segments || []);
      setTranscriptState({
        recordingId: updated.id,
        revision:
          transcriptStateRef.current?.recordingId === updated.id
            ? transcriptStateRef.current.revision
            : 0,
        segments: nextSegments,
        deferredById: {},
      });
      pushTranscriptHistory(
        `Edit text ${segmentIndex}`,
        previousSegments,
        nextSegments,
      );
      return true;
    } catch (error: unknown) {
      console.error("Failed to update segment text:", error);
      addNotification({ type: accepted ? "warning" : "error", message: accepted
        ? "Text saved, but the transcript could not be refreshed."
        : getErrorDetail(error) ?? "Failed to update segment text." });
      return accepted;
    }
  };

  const handleGlobalFindAndReplace = async (
    find: string,
    replace: string,
    options?: { caseSensitive?: boolean; useRegex?: boolean },
  ): Promise<boolean> => {
    if (!recording) return false;

    let replaced = false;
    try {
      await findAndReplace(recording.id, find, replace, options);
      replaced = true;

      await syncTranscriptState("full");
      const updated = await metadataReader.read(recording.id);
      if (updated) await storeRecordingRead(updated, false);

        } catch (error: unknown) {
      console.error("Failed to find and replace:", error);
      addNotification({ type: replaced ? "warning" : "error", message: replaced
        ? "Text replaced, but the page could not be refreshed."
        : getErrorDetail(error) ?? "Failed to find and replace." });
    }
    return replaced;
  };

  // A speaker renamed or merged in the speaker panel takes its new name into
  // the notes. The panel reads the recording and its transcript again straight
  // after, so this asks only for the replacement, rather than reading both
  // first as the find-and-replace bar does.
  const handleTitleSubmit = () => {
    setIsEditingTitle(false);
    if (!recording) return;
    const { id, name: previousName } = recording;
    const name = titleValue.trim();
    if (!name || name === previousName) {
      setTitleValue(previousName);
      return;
    }

    const save = ++titleSaveRef.current;
    const announce = (value: string) => {
      if (save === titleSaveRef.current) dispatchRecordingRenamed(id, value);
    };
    setTitleValue(name);
    // The page's own listener above applies it with the rail and the
    // dashboard, now rather than after the save, and a refusal (which the
    // shared action reports) puts the old name back in all of them.
    announce(name);
    void recordingActions.rename(id, name, { onError: () => announce(previousName) });
  };

  const handleColorChange = async (speakerLabel: string, colorKey: string) => {
    // Resolve label if it's a name
    let targetLabel = speakerLabel;
    if (recording?.speakers) {
      const speaker = recording.speakers.find(
        (s) =>
          s.diarization_label === speakerLabel ||
          s.name === speakerLabel ||
          s.local_name === speakerLabel ||
          s.global_speaker?.name === speakerLabel,
      );
      if (speaker) {
        targetLabel = speaker.diarization_label;
      }
    }

    setSpeakerColors((prev) => ({
      ...prev,
      [speakerLabel]: colorKey,
      [targetLabel]: colorKey, // Ensure both are updated
    }));

    if (recording) {
      try {
        await updateSpeakerColor(recording.id, targetLabel, colorKey);
        // Refresh recording to get updated speaker data. The colour moves the
        // transcript change counter itself, so the next poll loads the transcript.
        const updated = await metadataReader.read(recording.id);
        if (!updated) return;
        await storeRecordingRead(updated, false);

            } catch (e: unknown) {
        console.error("Failed to update speaker color", e);
        addNotification({ type: "error", message: "Failed to update speaker color." });
      }
    }
  };

  // Notes Handlers
  const applyNotesLifecycle = useCallback((id: string, state: NotesLifecycle, order: number) => {
    if (notesMutation.current !== order || !metadataReader.isActive()) return;
    metadataReader.invalidate();
    setRecording((current) => {
      if (!current?.transcript || current.id !== id || notesMutation.current !== order) return current;
      const updated = { ...current, transcript: { ...current.transcript,
        notes_status: state.notes_status, notes_run_id: state.notes_run_id, notes_progress: state.notes_progress,
        error_message: state.error_message ?? undefined, notes: state.notes ?? undefined,
        // The notes come from this answer, so the next save builds on their revision.
        notes_revision: state.notes_revision ?? current.transcript.notes_revision } };
      recordingRef.current = updated;
      return updated;
    });
  }, [metadataReader]);

  const handleGenerateNotes = useCallback(async (notesTemplateId?: number | null) => {
    const current = recordingRef.current;
    if (!current) return;
    const order = ++notesMutation.current;
    metadataReader.invalidate();
    setIsGeneratingNotes(true);
    try {
      const state = await generateNotesAction(current.id, notesTemplateId ?? null);
      if (state) applyNotesLifecycle(current.id, state, order);
      else if (notesMutation.current === order) {
        // Refused, by a run another tab started or by settings the run needs,
        // which the server has recorded: show its state now, not at the next poll.
        try {
          const updated = await metadataReader.read(current.id);
          if (updated && notesMutation.current === order) await storeRecordingRead(updated, true);
        } catch (refreshError: unknown) {
          console.error("Failed to refresh recording after notes error:", refreshError);
        }
      }
      if (notesMutation.current === order) setActivePanel("notes");
    } finally {
      if (notesMutation.current === order) {
        metadataReader.invalidate();
        setIsGeneratingNotes(false);
      }
    }
  }, [generateNotesAction, metadataReader, applyNotesLifecycle, storeRecordingRead, setActivePanel]);

  const handleCancelNotes = useCallback(async (notesRunId: string) => {
    const current = recordingRef.current;
    if (!current) return;
    const order = ++notesMutation.current;
    metadataReader.invalidate();
    const state = await cancelNotesAction(current.id, notesRunId);
    if (notesMutation.current === order) {
      metadataReader.invalidate();
      if (state) applyNotesLifecycle(current.id, state, order);
      setIsGeneratingNotes(false);
    }
  }, [cancelNotesAction, metadataReader, applyNotesLifecycle]);

  /**
   * Saves notes one at a time, each from the revision it was edited from.
   *
   * A shared meeting's notes can be edited by several people. Every save sends
   * the revision its text was based on (``baseRevision``, read when the save
   * runs), and the server refuses it with 409 if someone else saved since. A
   * save queued behind this tab's own earlier save builds on that save's
   * result instead, so quick successive saves are not each other's conflicts.
   *
   * On a real conflict nothing is saved, and the user chooses between the other
   * version and theirs. The outcome's ``resolution`` settles with that choice,
   * so the editor can hold the refused text until then. Typed text refused
   * because a run will still write the notes waits for the run's end instead
   * (``useWaitingNotesSave``), and is then sent with ``afterRun``. Undo and redo
   * put back text the page already has, so they are refused with a message.
   */
  const saveNotes = (
    notes: string,
    failureMessage: string,
    baseRevision: () => string | undefined = () => notesRevisionRef.current,
    { typed = true, afterRun = false } = {},
  ): Promise<NotesSaveOutcome> => {
    const recordingId = recording?.id;
    if (!recordingId) return Promise.resolve({ status: "failed" });
    if (typed) {
      typedNotesRef.current = { notes, base: baseRevision };
      typedSavesRef.current += 1;
      waitingNotesSave.supersede();
    }
    const typedSave = typedSavesRef.current;
    const followsOwnSave = notesSavesQueuedRef.current > 0;
    notesSavesQueuedRef.current += 1;
    const run = async (): Promise<NotesSaveOutcome> => {
      const base = followsOwnSave ? notesOwnRevisionRef.current : baseRevision();
      // A save behind a refused one is refused too: it builds on the same text.
      notesOwnRevisionRef.current = base;
      try {
        const saved = await updateNotes(recordingId, notes, base);
        if (typed) waitingNotesSave.settle();
        const revision = saved?.notes_revision;
        if (revision) {
          notesRevisionRef.current = revision;
          notesOwnRevisionRef.current = revision;
        }
        // A notes save moves the transcript change counter itself, so the read
        // keeps the page's and the next poll loads the transcript once, rather
        // than after every save.
        const updated = await metadataReader.read(recordingId);
        if (updated) await storeRecordingRead(updated, false);
        return { status: "saved", revision };
      } catch (e: unknown) {
        const conflict = notesConflictOf(e);
        const busy = isNotesBusy(e);
        if (busy) {
          // The run may have been started elsewhere: this page has to know of
          // it to see it end.
          void metadataReader
            .read(recordingId)
            .then((updated) => (updated ? storeRecordingRead(updated, false) : undefined))
            .catch(() => undefined);
        }
        // Text that waited goes on waiting whatever stopped it this time.
        if (typed && !conflict && (busy || waitingNotesSave.isWaiting())) {
          if (typedSave !== typedSavesRef.current) return { status: "superseded" };
          const resolution = waitingNotesSave.hold(notes, busy ? "run" : "failure", () =>
            saveNotes(notes, failureMessage, () => base, { afterRun: true }),
          );
          return { status: "waiting", resolution };
        }
        if (conflict) {
          if (typed) waitingNotesSave.settle();
          notesRevisionRef.current = conflict.notes_revision;
          const resolution = new Promise<NotesConflictChoice>((resolve) => {
            addNotification({
              type: "warning",
              persistent: true,
              message: afterRun
                ? "The notes were written again while you were editing, so your last change was not saved."
                : "Someone else changed these notes while you were editing, so your last change was not saved.",
              actions: [
                {
                  label: afterRun ? "Show the new notes" : "Show their version",
                  variant: "primary",
                  onClick: () => {
                    void metadataReader.read(recordingId).then(async (updated) => {
                      if (updated) await storeRecordingRead(updated, false);
                      resolve({ choice: "theirs" });
                    });
                  },
                },
                {
                  label: "Keep mine",
                  onClick: () => {
                    // Mine is what the editor holds, which may have moved on.
                    // Text typed into the other version since is another edit.
                    const newest = typedNotesRef.current;
                    void saveNotes(
                      typed && newest.base() === base ? newest.notes : notes,
                      failureMessage,
                      () => conflict.notes_revision,
                      { typed },
                    ).then((outcome) => resolve({ choice: "mine", outcome }));
                  },
                },
              ],
            });
          });
          return { status: "conflict", resolution };
        }
        console.error(failureMessage, e);
        addNotification({
          type: "error",
          message: (busy && getErrorDetail(e)) || failureMessage,
        });
        return { status: "failed" };
      } finally {
        notesSavesQueuedRef.current -= 1;
      }
    };
    const next = notesSaveChainRef.current.then(run, run);
    notesSaveChainRef.current = next;
    return next;
  };

  const handleNotesChange = async (
    notes: string,
    baseRevision?: () => string | undefined,
  ): Promise<NotesSaveOutcome> => {
    if (!recording) return { status: "failed" };

    // Always push current notes to history (even if null) before making changes.
    // While a save waits they are there already.
    if (waitingNotes === null) {
      setNotesHistory((prev) => [...prev, recording.transcript?.notes ?? null]);
    }
    setNotesFuture([]); // Clear redo stack

    return saveNotes(notes, "Failed to update notes.", baseRevision);
  };

  // Undo and redo wait for typed text that is not saved yet: it is in neither
  // list, so putting older notes back would lose it.
  const canStepNotes = !!recording && !notesRunUnderWay && waitingNotes === null;

  const handleNotesUndo = async () => {
    if (notesHistory.length === 0 || !recording || !canStepNotes) return;

    const previousNotes = notesHistory[notesHistory.length - 1];
    const currentNotes = recording.transcript?.notes ?? null;

    setNotesFuture((prev) => [currentNotes, ...prev]);
    setNotesHistory((prev) => prev.slice(0, -1));

    // Checked against the revision this tab's own last save left, not a later
    // poll's: restoring older text over someone else's edit is a conflict.
    const { status } = await saveNotes(
      previousNotes || "",
      "Failed to undo notes changes.",
      () => notesOwnRevisionRef.current,
      { typed: false },
    );
    if (status === "failed") {
      setNotesHistory((prev) => [...prev, previousNotes]);
      setNotesFuture((prev) => prev.slice(1));
    }
  };

  const handleNotesRedo = async () => {
    if (notesFuture.length === 0 || !recording || !canStepNotes) return;

    const nextNotes = notesFuture[0];
    const currentNotes = recording.transcript?.notes ?? null;

    setNotesHistory((prev) => [...prev, currentNotes]);
    setNotesFuture((prev) => prev.slice(1));

    const { status } = await saveNotes(
      nextNotes || "",
      "Failed to redo notes changes.",
      () => notesOwnRevisionRef.current,
      { typed: false },
    );
    if (status === "failed") {
      setNotesHistory((prev) => prev.slice(0, -1));
      setNotesFuture((prev) => [nextNotes, ...prev]);
    }
  };

  const handleMeetingEdgeFocusChange = useCallback(async (focus: string) => {
    if (!recording?.id) return;

    await updateMeetingEdgeFocus(recording.id, focus);
  }, [recording?.id]);

  const handleMeetingEdgeContextLevelChange = useCallback(
    async (level: number) => {
      const previousLevel = meetingEdgeContextLevel;
      setMeetingEdgeContextLevel(level);

      try {
        await updateSettings({ meeting_edge_context_level: level });

            } catch (error: unknown) {
        setMeetingEdgeContextLevel(previousLevel);
        throw error;
      }
    },
    [meetingEdgeContextLevel],
  );

  const handleExport = async (selection: ExportSelection) => {
    if (!recording) return;
    if (selection.kind === "audio") {
      // Reports its own failures, with what went wrong.
      await recordingActions.exportAudio(recording);
      return;
    }
    try {
      await exportContent(
        recording.id,
        selection.sections,
        selection.format,
        speakerColors,
        selection.includeNotes,
      );
    } catch (error: unknown) {
      console.error("Export failed:", error);
      addNotification({
        type: "error",
        message: "Export failed. Please check the logs.",
      });
    }
  };

  const speakerMap = useMemo(() => {
    const speakers = buildRecordingSpeakerDisplayMap(transcriptSpeakers ? [...transcriptSpeakers] : undefined, globalSpeakerById);
    // A live label has no speaker of the recording, so no name is replaced.
    return { ...transcriptSpeakerNames, ...speakers };
  }, [globalSpeakerById, transcriptSpeakers, transcriptSpeakerNames]);
  const refreshPeople = useCallback(async () => {
    const current = recordingRef.current;
    try {
      setGlobalSpeakers(
        current && !ownsRecording(current)
          ? await getSpeakerCandidates(current.id)
          : await getGlobalSpeakers(),
      );
    }
    catch (error) { console.error("Failed to refresh People after speaker naming", error); }
  }, []);
  const presentedRecording = useMemo(() => recording && hasRetainedPublication
    ? { ...recording, speakers: transcriptSpeakers ? [...transcriptSpeakers] : recording.speakers }
    : recording, [recording, hasRetainedPublication, transcriptSpeakers]);

  return {
    // Core data
    recording: presentedRecording,
    setRecording,
    audioClock,
    timelineNotes,
    noteEdits,
    globalSpeakers,
    refreshPeople,
    loading,
    showMeetingEdge,
    meetingEdgeContextLevel,
    // Derived
    isInFlightRecording,
    localCaptureActive,
    canPlayback,
    canExport,
    liveTranscript,
    usesInFlightTranscript,
    transcriptIsAuthoritative,
    hasRetainedPublication,
    transcriptSegments,
    deferredTranscriptUtteranceIds,
    speakerMap,
    speakerColors,
    history,
    future,
    isUndoing,
    isGeneratingNotes,
    canUndoNotes: canStepNotes && notesHistory.length > 0,
    canRedoNotes: canStepNotes && notesFuture.length > 0,
    waitingNotes,
    // Player
    audioRef,
    currentTime,
    isPlaying,
    setIsPlaying,
    // Title editing
    isEditingTitle,
    setIsEditingTitle,
    titleValue,
    setTitleValue,
    // Panels / layout
    activePanel,
    setActivePanel,
    chatPanelHeight,
    setChatPanelHeight,
    compactChatPanelHeight,
    isCompact,
    showExportModal,
    setShowExportModal,
    // Mobile
    isMobile,
    isMobileChatOpen,
    setIsMobileChatOpen,
    isMobileHeaderActionsOpen,
    setIsMobileHeaderActionsOpen,
    setIsPanelResizing,
    // Navigation
    navigateToRecordings,
    // Handlers
    fetchRecording,
    refreshRecordingView,
    refreshRecordingMetadata,
    handleTimeUpdate,
    handlePlaySegment,
    handlePause,
    handleResume,
    handleUndo,
    handleRedo,
    handleRenameSpeaker,
    handleUpdateSegmentSpeaker,
    handleUpdateSegmentText,
    handleGlobalFindAndReplace,
    handleTitleSubmit,
    handleColorChange,
    handleGenerateNotes,
    handleCancelNotes,
    handleNotesChange,
    handleNotesUndo,
    handleNotesRedo,
    handleMeetingEdgeFocusChange,
    handleMeetingEdgeContextLevelChange,
    handleExport,
    setActiveTranscriptEditId,
  };
}
