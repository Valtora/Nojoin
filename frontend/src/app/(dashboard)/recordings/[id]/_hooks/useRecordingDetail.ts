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
  isFinalNotesRefusal,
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
  RecordingId,
  RecordingSpeaker,
  TranscriptSpeakerAssignment,
  NotesLifecycle,
} from "@/types";
import { recordingEtag } from "@/lib/api/recordingEtags";
import { useNotificationStore } from "@/lib/notificationStore";
import type { NotesPutResult, NotesSaveOutcome } from "@/lib/notesSave";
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
import { buildRollingSpeakerCorrectionHistory } from "@/lib/transcriptSegments";
import { useDragSelectionLock } from "@/lib/useDragSelectionLock";
import { useOnDepsChange } from "@/lib/useOnDepsChange";
import { isRecordingUnderWay, pollWhileVisible } from "@/lib/visiblePoll";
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
import { createFirstTranscriptRead } from "./firstTranscriptRead";
import { useLiveAiNotices } from "./useLiveAiNotices";
import { useRecordingNotFound } from "./useRecordingNotFound";
import { useRecordingPanel } from "./useRecordingPanel";
import { useRecordingTranscript } from "./useRecordingTranscript";
import { useUnsavedNotes } from "./useUnsavedNotes";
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
  // What this tab has sent over one revision that is on the server, or may be:
  // an answer can be lost.
  const notesSentRef = useRef<{ base?: string; texts: Set<string> }>({ texts: new Set() });
  const loadedNotesRevision = recording?.transcript?.notes_revision;
  const loadedNotes = recording?.transcript?.notes ?? "";
  useEffect(() => {
    notesRevisionRef.current = loadedNotesRevision;
    // Somebody else's notes: they have replaced what this tab sent, so if it
    // comes back, they have put it back.
    if (!notesSentRef.current.texts.has(loadedNotes)) notesSentRef.current.texts.clear();
  }, [loadedNotesRevision, loadedNotes]);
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
  const [firstTranscriptRead] = useState(createFirstTranscriptRead);
  const isInFlightRecording = isRecordingInFlight(recording);
  const notesRunUnderWay =
    isInFlightRecording || isGeneratingNotes || recording?.transcript?.notes_status === "generating";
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
    transcriptSegments, deferredTranscriptUtteranceIds,
    transcriptSpeakerNames, transcriptSpeakers, liveTranscript, usesInFlightTranscript, transcriptIsAuthoritative,
    hasRetainedPublication, transcriptLoading,
    history, future, isUndoing, heldTranscript, syncTranscriptState, pushTranscriptHistory,
    setActiveTranscriptEditId, handleUndo, handleRedo,
  } = useRecordingTranscript(recording, setRecording, localCaptureActive, firstTranscriptRead);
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

  const fetchRecording = useCallback(async ({ withTranscript = false } = {}) => {
    let id: string | null = null;
    try {
      ({ id } = await params);
      if (withTranscript && metadataReader.isActive()) firstTranscriptRead.start(id);
      const speakersAndSettings = Promise.all([getGlobalSpeakers().catch(() => []), getSettings().catch(() => null)]);
      const recData = await metadataReader.read(id);
      if (!recData || !metadataReader.isCurrent(recData)) return null;
      recordingNotFound.loaded(id);
      recordingNotFound.found();
      // In flight, the live feed reads the lines, or there are none to read.
      if (isRecordingInFlight(recData)) firstTranscriptRead.drop();
      setRecording(recData);
      // The counter just stored is the one this ETag covers.
      idleEtagRef.current = recordingEtag(recData);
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
      firstTranscriptRead.drop();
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
  }, [addNotification, firstTranscriptRead, metadataReader, params, router, recordingNotFound]);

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
      idleEtagRef.current = null;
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
    void fetchRecording({ withTranscript: true });
    return firstTranscriptRead.drop;
  }, [fetchRecording, firstTranscriptRead]);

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

    const stopPolling = pollWhileVisible(async () => {
      // The wait for missing audio is over, perhaps while the tab was hidden
      // and read nothing, so this read is the last rather than none.
      const lastRead = !idle && currentPollIntervalMs() === null;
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
        if (lastRead) stopPolling();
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
    }, pollIntervalMs, () => isRecordingUnderWay(recording));

    return stopPolling;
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
        const held = heldTranscript();
        const reply = await updateTranscriptUtteranceSpeaker(
          recording.id,
          segment.id,
          nextAssignment,
          segment.revision,
          held?.revision,
        );
        accepted = true;
        const syncResult = await syncTranscriptState("delta", {
          deferActiveEdit: false,
          edit: { held, reply },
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
        if (!updated) return true;
        const syncResult = await syncTranscriptState("full");
        if (!metadataReader.isCurrent(updated)) return true;
        setRecording(updated);
        if (syncResult) {
          pushTranscriptHistory(
            `Change speaker ${segmentIndex}`,
            previousSegments,
            syncResult.segments,
          );
        }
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
        const held = heldTranscript();
        const reply = await updateTranscriptUtteranceText(
          recording.id,
          segment.id,
          text,
          segment.revision,
          held?.revision,
        );
        accepted = true;
        const syncResult = await syncTranscriptState("delta", {
          deferActiveEdit: false,
          edit: { held, reply, complete: true },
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
      if (!updated) return true;
      const syncResult = await syncTranscriptState("full");
      if (!metadataReader.isCurrent(updated)) return true;
      setRecording(updated);
      if (syncResult) {
        pushTranscriptHistory(
          `Edit text ${segmentIndex}`,
          previousSegments,
          syncResult.segments,
        );
      }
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
      const held = heldTranscript();
      const reply = await findAndReplace(recording.id, find, replace, options, held?.revision);
      replaced = true;

      await syncTranscriptState("full", { edit: { held, reply, complete: true } });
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

  /** Shows notes the server has answered with, before the page next reads them. */
  const showNotes = (recordingId: RecordingId, notes: string | null, revision: string | undefined) => {
    metadataReader.invalidate();
    notesRevisionRef.current = revision ?? notesRevisionRef.current;
    setRecording((current) => current?.transcript && current.id === recordingId
      ? { ...current, transcript: { ...current.transcript, notes: notes ?? undefined,
          notes_revision: revision ?? current.transcript.notes_revision } }
      : current);
  };

  /** Reads the recording after an answer about its notes. The next poll makes up for a failure. */
  const refreshAfterNotes = async (recordingId: RecordingId) => {
    try {
      // A notes save moves the transcript change counter itself, so the read
      // keeps the page's and the next poll loads the transcript once, rather
      // than after every save.
      const updated = await metadataReader.read(recordingId);
      if (updated) await storeRecordingRead(updated, false);
    } catch (e: unknown) {
      console.error("Failed to refresh recording after its notes:", e);
    }
  };

  /**
   * Sends notes to the server, one save at a time.
   *
   * A shared meeting's notes can be edited by several people. Every save sends
   * the revision its text was based on (``baseRevision``, read when the save
   * runs), and the server refuses it with 409 if someone else saved since. A
   * save queued behind this tab's own earlier save builds on that save's
   * result instead, so quick successive saves are not each other's conflicts.
   * Nor is a save this tab made from the same notes, such as one whose answer
   * was lost: the text typed on from it goes over it.
   * What an unsaved edit does next is for ``useUnsavedNotes``.
   */
  const putNotes = (
    notes: string,
    baseRevision: () => string | undefined,
  ): Promise<NotesPutResult> => {
    const recordingId = recording?.id;
    if (!recordingId) return Promise.resolve({ status: "refused", message: null });
    const followsOwnSave = notesSavesQueuedRef.current > 0;
    notesSavesQueuedRef.current += 1;
    const attempt = async (base: string | undefined): Promise<NotesPutResult> => {
      // A save behind a refused one is refused too: it builds on the same text.
      notesOwnRevisionRef.current = base;
      if (notesSentRef.current.base !== base) notesSentRef.current = { base, texts: new Set() };
      const { texts } = notesSentRef.current;
      const sentBefore = texts.has(notes);
      texts.add(notes);
      /** This try is known not to have been saved. An earlier one may have been. */
      const notSaved = () => {
        if (!sentBefore) texts.delete(notes);
      };
      const landed = async (shown: string, revision?: string): Promise<NotesPutResult> => {
        if (revision) notesOwnRevisionRef.current = revision;
        showNotes(recordingId, shown, revision);
        await refreshAfterNotes(recordingId);
        return { status: "saved", revision };
      };
      try {
        const saved = await updateNotes(recordingId, notes, base);
        return await landed(saved?.notes ?? notes, saved?.notes_revision);
      } catch (e: unknown) {
        const conflict = notesConflictOf(e);
        if (conflict) {
          // They hold this very text: an earlier try was saved, and only its
          // answer was lost.
          if (conflict.notes === notes) return landed(notes, conflict.notes_revision);
          if (texts.has(conflict.notes ?? "")) return attempt(conflict.notes_revision);
          notSaved();
          return { status: "conflict", base, revision: conflict.notes_revision, notes: conflict.notes };
        }
        const busy = isNotesBusy(e);
        if (!busy && !isFinalNotesRefusal(e)) {
          console.error("Failed to save notes:", e);
          return { status: "failure", base };
        }
        notSaved();
        // The page has to know of a run somebody else started to see it end,
        // and of what the caller may no longer do.
        void refreshAfterNotes(recordingId);
        const message = getErrorDetail(e);
        return busy ? { status: "run", base, message } : { status: "refused", message };
      }
    };
    const run = () =>
      attempt(followsOwnSave ? notesOwnRevisionRef.current : baseRevision()).finally(() => {
        notesSavesQueuedRef.current -= 1;
      });
    const next = notesSaveChainRef.current.then(run, run);
    notesSaveChainRef.current = next;
    return next;
  };

  const { unsavedNotes, notesHeld, save: saveNotes } = useUnsavedNotes({
    runUnderWay: notesRunUnderWay,
    put: putNotes,
    showTheirs: ({ notes, revision }) => {
      const shown = recordingRef.current;
      if (!shown) return;
      showNotes(shown.id, notes, revision);
      void refreshAfterNotes(shown.id);
    },
  });

  const handleNotesChange = async (
    notes: string,
    baseRevision: () => string | undefined = () => notesRevisionRef.current,
  ): Promise<NotesSaveOutcome> => {
    if (!recording) return { status: "failed" };

    // Always push current notes to history (even if null) before making changes.
    // While an edit is held they are there already.
    if (!notesHeld) {
      setNotesHistory((prev) => [...prev, recording.transcript?.notes ?? null]);
    }
    setNotesFuture([]); // Clear redo stack

    return saveNotes(notes, baseRevision);
  };

  // Undo and redo wait for typed text that is not saved yet: it is in neither
  // list, so putting older notes back would lose it.
  const canStepNotes = !!recording && !notesRunUnderWay && !notesHeld;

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
      () => notesOwnRevisionRef.current,
      "Failed to undo notes changes.",
    );
    if (status === "superseded") {
      // Typed over while it was in conflict: both are older than that text.
      setNotesHistory((prev) => [...prev, previousNotes, currentNotes]);
    } else if (status !== "saved") {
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
      () => notesOwnRevisionRef.current,
      "Failed to redo notes changes.",
    );
    if (status === "failed" || status === "theirs") {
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
    transcriptLoading,
    deferredTranscriptUtteranceIds,
    speakerMap,
    speakerColors,
    history,
    future,
    isUndoing,
    isGeneratingNotes,
    canUndoNotes: canStepNotes && notesHistory.length > 0,
    canRedoNotes: canStepNotes && notesFuture.length > 0,
    unsavedNotes,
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
