"use client";

import { useCallback, useMemo, useRef, useState, type ReactNode, type RefObject } from "react";
import { canEditRecording, ownerLabel, ownsRecording } from "@/lib/sharing/access";
import { AlertCircle, AlertTriangle, RefreshCw } from "lucide-react";

import ReprocessDialog from "@/components/ReprocessDialog";
import TranscriptView from "@/components/TranscriptView";
import Button from "@/components/ui/Button";
import type { LiveTranscript } from "@/components/transcript/_hooks/useLiveTranscript";
import type { LiveTranscriptPresentation } from "@/components/transcript/liveTranscriptPresentation";
import type { LiveLineHandlers } from "@/components/transcript/LiveLineEditor";
import { useLiveSpeakerNaming } from "@/components/transcript/_hooks/useLiveSpeakerNaming";
import { useStableCallback } from "@/components/transcript/_hooks/useStableCallback";
import { isLiveCaptureInProgress } from "@/lib/liveCapture";
import { useOnDepsChange } from "@/lib/useOnDepsChange";
import type { NoteSelection } from "@/lib/notes/noteOutbox";
import { ClientStatus } from "@/types";
import RecordingUnsavedNotes from "@/components/notes/RecordingUnsavedNotes";
import { inlineNotes, shownNotes, type OutboxDraft } from "@/lib/notes/noteOutbox";
import type { EditableNote, NoteEdits } from "@/lib/notes/useNoteEdits";
import { selectNoteList, useNoteOutbox } from "@/lib/notes/useNoteOutbox";
import type { SpeakerNameDecision } from "@/lib/speakerNameReview";
import { useSpeakerNameReview } from "@/lib/useSpeakerNameReview";
import { useNotificationStore } from "@/lib/notificationStore";
import { transcriptLineActions } from "@/components/recordings/_hooks/transcriptLineActions";
import { isRecordingInFlight } from "../_hooks/recordingDetailUtils";
import {
  RecordingStatus,
  type GlobalSpeaker,
  type Recording,
  type RecordingSpeaker,
  type TimelineNote,
  type TranscriptSegment,
  type TranscriptSpeakerAssignment,
} from "@/types";

// One empty list for every render, so the transcript's memoised lines hold.
const NO_SPEAKERS: readonly RecordingSpeaker[] = Object.freeze([]);
const IGNORE_LIVE_NAMES = () => {};
/** Unsaved notes shown on their line; the rest are listed above the transcript. */
const INLINE_NOTES = ["point", "selection"] as const;
const LISTED_NOTES = ["head", "tail"] as const;
/** What a run that failed after transcription shows, by the stage it names (#1281). */
const FAILED_AFTER_TRANSCRIPTION_LINES: Record<string, string> = {
  speakers: "Speakers could not be identified.",
  other: "Processing failed after transcription.",
};

interface RunFailure {
  title: string;
  /** Why the run failed, as stored; null when the caller may not read it. */
  reason: string | null;
}

/**
 * Why the last run failed, above the transcript. Only the owner can reprocess
 * a meeting, so only the owner is offered Retry processing; anyone else it is
 * shared with is told who can. Nobody is once the server has nothing to retry
 * with: the reason says what to do instead.
 */
function RunFailureNotice({ failure, processed, recording, onRetry }: {
  failure: RunFailure;
  /** The run failed after publishing its transcript, so the meeting reads as processed. */
  processed: boolean;
  recording: Recording;
  onRetry: () => void;
}) {
  const body = (
    <div className="min-w-0 space-y-1">
      <p className="font-semibold">{failure.title}</p>
      {failure.reason ? <p className="wrap-anywhere">{failure.reason}</p> : null}
      {recording.can_retry === false ? null : ownsRecording(recording) ? (
        <Button
          size="sm"
          className="mt-2"
          iconLeft={<RefreshCw aria-hidden="true" className="h-4 w-4" />}
          onClick={onRetry}
        >
          Retry processing
        </Button>
      ) : (
        <p>
          {recording.owner
            ? `Only the owner, ${ownerLabel(recording)}, can retry processing.`
            : "Only the owner can retry processing."}
        </p>
      )}
    </div>
  );
  return processed ? (
    <div
      role="status"
      className="m-4 flex shrink-0 items-start gap-3 rounded-lg border border-status-warning-border bg-status-warning-bg p-4 text-sm text-status-warning-fg"
    >
      <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
      {body}
    </div>
  ) : (
    <div
      role="alert"
      className="m-4 flex shrink-0 items-start gap-3 rounded-lg border border-status-danger-border bg-status-danger-bg p-4 text-sm text-status-danger-fg"
    >
      <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
      {body}
    </div>
  );
}

interface TranscriptSectionProps {
  liveTranscript?: LiveTranscript;
  liveNoteBoxRef?: RefObject<HTMLTextAreaElement | null>;
  active: boolean;
  recording: Recording;
  inFlightContent?: ReactNode;
  canPlayback?: boolean;
  canExport?: boolean;
  transcriptIsAuthoritative?: boolean;
  /** A reprocess's publication is on screen, from its start until its result is read. */
  hasRetainedPublication?: boolean;
  /** The recording's notes as last listed; null while they load. */
  timelineNotes?: readonly TimelineNote[] | null;
  /** The page's note edits, which Your notes shares. */
  noteEdits: NoteEdits;
  transcriptSegments: TranscriptSegment[];
  /** The recording has lines and the page is still reading them. */
  transcriptLoading?: boolean;
  currentTime: number;
  isPlaying: boolean;
  speakerMap: Record<string, string>;
  speakerColors: Record<string, string>;
  globalSpeakers: GlobalSpeaker[];
  canUndo: boolean;
  canRedo: boolean;
  deferredTranscriptUtteranceIds: string[];
  onPlaySegment: (start: number, end?: number) => void | Promise<void>;
  onPause: () => void;
  onResume: () => void;
  onRenameSpeaker: (label: string, newName: string) => void | boolean | Promise<void | boolean>;
  /** Reloads the recording, after a line confirms or dismisses a suggested name. */
  onRefresh: () => void;
  onUpdateSegmentSpeaker: (
    segment: TranscriptSegment,
    assignment: TranscriptSpeakerAssignment,
  ) => void | boolean | Promise<void | boolean>;
  onUpdateSegmentText: (
    segment: TranscriptSegment,
    text: string,
  ) => void | boolean | Promise<void | boolean>;
  onFindAndReplace: (
    find: string,
    replace: string,
    options?: { caseSensitive?: boolean; useRegex?: boolean },
  ) => void | Promise<void | boolean>;
  onUndo: () => void;
  onRedo: () => void;
  onExport: () => void;
  onActiveEditUtteranceChange: (id: string | null) => void;
}

export default function TranscriptSection({
  liveTranscript,
  liveNoteBoxRef,
  active,
  recording,
  inFlightContent,
  canPlayback = true,
  canExport = true,
  transcriptIsAuthoritative = false,
  hasRetainedPublication = false,
  timelineNotes,
  noteEdits,
  transcriptSegments,
  transcriptLoading = false,
  currentTime,
  isPlaying,
  speakerMap,
  speakerColors,
  globalSpeakers,
  canUndo,
  canRedo,
  deferredTranscriptUtteranceIds,
  onPlaySegment,
  onPause,
  onResume,
  onRenameSpeaker,
  onRefresh,
  onUpdateSegmentSpeaker,
  onUpdateSegmentText,
  onFindAndReplace,
  onUndo,
  onRedo,
  onExport,
  onActiveEditUtteranceChange,
}: TranscriptSectionProps) {
  const { addNotification } = useNotificationStore();
  const usesLiveFeed = liveTranscript !== undefined;
  const lineActions = useMemo(() => transcriptLineActions((message) =>
    addNotification({ type: "error", message })), [addNotification]);
  const applyLiveNames = liveTranscript?.applyLiveSpeakerNames ?? IGNORE_LIVE_NAMES;
  const liveNaming = useLiveSpeakerNaming(
    recording.id, applyLiveNames, liveTranscript?.refresh, liveTranscript?.applyLiveSpeakerMerges,
    liveTranscript?.applyLiveSpeakerSuggestions,
  );
  const activeCapture = isLiveCaptureInProgress(recording);
  // Terminal metadata can precede the replacement read; an open editor can
  // defer its old row even after that read. Wait for the displayed replacement.
  const awaitingPublication = (!transcriptIsAuthoritative || deferredTranscriptUtteranceIds.length > 0) &&
    hasRetainedPublication;
  const canEditNotes = canEditRecording(recording);
  // A meeting shared with the caller to view only is never editable here.
  const readOnly =
    !canEditRecording(recording) ||
    ((isRecordingInFlight(recording) || awaitingPublication) && !activeCapture);
  const transcriptStatus = recording.transcript?.transcript_status;
  // The live presentation is a capture's own run: recording, paused, or
  // processing what it heard (only capture start makes a "processing"
  // transcript). It holds until the finished transcript takes over. A later
  // run over a finished transcript (notes, speaker inference, a settled
  // meeting's reprocess) reads the feed in the finished presentation, opened
  // during the run or before it, and through its publication.
  const captureRun = activeCapture || transcriptStatus === "processing";
  const [presentFeed, setPresentFeed] = useState(usesLiveFeed && captureRun);
  useOnDepsChange([usesLiveFeed, captureRun], () => {
    if (!usesLiveFeed) setPresentFeed(false);
    else if (captureRun) setPresentFeed(true);
  });
  // The one handler guard: a control drawn before the view turned read-only
  // can still be used. Refresh follows the selected reader after a write.
  const refreshSelectedReader = useStableCallback(liveTranscript?.refresh ?? onRefresh);
  const nameReview = useSpeakerNameReview({ recordingId: recording.id, onRefresh });
  const reviewSpeakerName = async (label: string, name: string, decision: SpeakerNameDecision) => {
    if (!readOnly) await nameReview.review({ labels: [label], name }, decision);
  };
  // The listed notes and those saved from this page since, less any it
  // discarded: the outbox outlives the live view, and its notes land here.
  // A note added here from a line's menu shows on its line while it saves;
  // the others still on their way are listed above the transcript.
  const { outbox, snapshot: outboxState } = useNoteOutbox(recording.id, selectNoteList);
  // Edits, moves and deletes made here or in Your notes show at once: a finished
  // recording's list is not fetched again.
  const { apply: applyEdits, edit: editNote, remove: removeNote, move: moveNote } = noteEdits;
  const notes = useMemo(
    () =>
      applyEdits([
        ...shownNotes(timelineNotes, outboxState).filter((note) => note.kind === "head" || note.kind === "tail"),
        ...inlineNotes(timelineNotes, outboxState, INLINE_NOTES),
      ]),
    [applyEdits, timelineNotes, outboxState],
  );
  const sectionRef = useRef<HTMLDivElement>(null);
  const durationSeconds = recording.duration_seconds;
  const readEndMs = useCallback(
    () => Math.round((durationSeconds ?? 0) * 1000),
    [durationSeconds],
  );
  const focusSection = useCallback(() => sectionRef.current?.focus(), []);
  const addNote = useCallback((note: OutboxDraft) => outbox.submit(note), [outbox]);
  const noteOnLine = useCallback((selection: NoteSelection) => {
    outbox.setDraft({ ...outbox.getSnapshot().draft, selection });
    liveNoteBoxRef?.current?.focus();
  }, [outbox, liveNoteBoxRef]);
  // On a line still settling: the box's next note is a typed note anchored at
  // the line's start, quoting nothing.
  const noteAtTime = useCallback((atMs: number) => {
    outbox.setDraft({
      ...outbox.getSnapshot().draft, selection: null, mode: "typing", typingStartMs: atMs, typingStartFromLine: true,
    });
    liveNoteBoxRef?.current?.focus();
  }, [outbox, liveNoteBoxRef]);
  const recordingId = recording.id;
  const liveLineHandlers = useMemo<LiveLineHandlers>(() => {
    const write = async (save: () => Promise<boolean>) => {
      if (readOnly) return false;
      const saved = await save();
      if (saved) refreshSelectedReader();
      return saved;
    };
    return {
      editText: (segment, text) => write(() => lineActions.editTranscriptLine(recordingId, segment, text)),
      changeSpeaker: (segment, assignment) =>
        write(() => lineActions.assignTranscriptLine(recordingId, segment, assignment)),
      split: (segment, wordId) => write(() => lineActions.splitTranscriptLine(recordingId, segment, wordId)),
    };
  }, [recordingId, refreshSelectedReader, readOnly, lineActions]);
  // Only a processed recording takes background choices (#1204); the server
  // refuses them while it records or processes.
  const canSetBackground = !readOnly && recording.status === RecordingStatus.PROCESSED && !presentFeed;
  const setLineBackground = useCallback(async (segment: TranscriptSegment, background: boolean) => {
    if (!canSetBackground) return false;
    const saved = await lineActions.backgroundTranscriptLine(recordingId, segment, background);
    if (saved) {
      refreshSelectedReader();
      // The notes are now out of date; the recording read says so.
      if (liveTranscript) onRefresh();
    }
    return saved;
  }, [canSetBackground, lineActions, recordingId, refreshSelectedReader, liveTranscript, onRefresh]);
  const paused = recording.status === RecordingStatus.PAUSED || recording.client_status === ClientStatus.PAUSED;
  const hasLoaded = liveTranscript?.hasLoaded ?? false;
  const liveBehind = activeCapture && (liveTranscript?.liveBehind ?? false);
  const live = useMemo<LiveTranscriptPresentation | undefined>(() => usesLiveFeed && presentFeed ? ({
    hasLoaded, capturing: activeCapture, isPaused: paused, liveBehind, lineHandlers: liveLineHandlers,
    onNoteOnLine: activeCapture ? noteOnLine : undefined,
    onNoteAtTime: activeCapture ? noteAtTime : undefined,
    onRenameLiveSpeaker: activeCapture ? liveNaming.renameLiveSpeaker : undefined,
    onMergeLiveSpeaker: activeCapture ? liveNaming.mergeLiveSpeaker : undefined,
    liveSpeakerSuggestions: activeCapture ? liveTranscript?.liveSpeakerSuggestions : undefined,
    liveSpeakerSuggestionSources: liveTranscript?.liveSpeakerSuggestionSources,
    liveSpeakerSuggestionStarts: liveTranscript?.liveSpeakerSuggestionStarts,
    onDismissLiveSpeakerSuggestion: activeCapture ? liveNaming.dismissLiveSpeakerSuggestion : undefined,
    loadPeopleNames: liveNaming.loadPeopleNames,
  }) : undefined, [usesLiveFeed, presentFeed, hasLoaded, paused, liveBehind, liveLineHandlers, activeCapture,
    noteOnLine, noteAtTime, liveNaming.renameLiveSpeaker, liveNaming.mergeLiveSpeaker, liveNaming.loadPeopleNames,
    liveTranscript?.liveSpeakerSuggestions, liveTranscript?.liveSpeakerSuggestionSources,
    liveTranscript?.liveSpeakerSuggestionStarts,
    liveNaming.dismissLiveSpeakerSuggestion]);
  const discardNote = useCallback(
    (key: string) => {
      outbox.discard(key);
      if (liveNoteBoxRef?.current) liveNoteBoxRef.current.focus();
      else focusSection();
    },
    [outbox, focusSection, liveNoteBoxRef],
  );
  const deleteNote = useCallback(
    async (note: EditableNote) => {
      const refusal = await removeNote(note);
      if (refusal === null) focusSection();
      return refusal;
    },
    [removeNote, focusSection],
  );
  // A failure is reported, never shown as an empty transcript, which would let
  // a crashed run pass for a silent meeting: a failed transcription with its
  // reason, any other with the step it stopped at. Only while the recording
  // is in ERROR: a retry or speaker-inference run moves it back to
  // processing, and the old failure no longer applies then.
  const failure: RunFailure | null = recording.status === RecordingStatus.ERROR
    ? transcriptStatus === "error"
      ? { title: "Transcription failed", reason: recording.transcript?.error_message || "Transcription failed." }
      : { title: "Processing failed", reason: recording.processing_step || "Processing stopped before it finished." }
    : null;
  // A run that failed after publishing its transcript leaves the meeting
  // processed, showing what it published (#1281). Everyone reads which stage
  // failed; the stored reason can carry an exception's text, so only those
  // who can edit read it.
  const failedStage = recording.failed_after_transcription;
  const processedWithProblem: RunFailure | null = failure === null && failedStage
    ? {
      title: FAILED_AFTER_TRANSCRIPTION_LINES[failedStage] ?? FAILED_AFTER_TRANSCRIPTION_LINES.other,
      reason: canEditRecording(recording) ? recording.processing_step || null : null,
    }
    : null;
  const shownFailure = failure ?? processedWithProblem;
  const retryable = shownFailure !== null && recording.can_retry !== false;
  const [retrying, setRetrying] = useState(false);
  // A retry started elsewhere ends the failure: the dialog does not come
  // back with the next one.
  useOnDepsChange([retryable], () => {
    if (!retryable) setRetrying(false);
  });
  // An in-flight recording's polls carry no transcript, so a retained one
  // first paints from its utterances read.
  const loadingRetained = hasRetainedPublication && !transcriptIsAuthoritative;
  const waitingText = loadingRetained || transcriptLoading
    ? "Loading the transcript." : "No transcript available yet.";
  const hasLines = transcriptSegments.length > 0 || transcriptLoading;

  return (
    <div
      ref={sectionRef}
      tabIndex={-1}
      role="tabpanel"
      id="panel-transcript"
      aria-labelledby="tab-transcript"
      className={`absolute inset-0 flex flex-col outline-none ${active ? "z-10 visible" : "z-0 invisible"}`}
    >
      {shownFailure ? (
        <RunFailureNotice
          failure={shownFailure}
          processed={failure === null}
          recording={recording}
          onRetry={() => setRetrying(true)}
        />
      ) : null}
      <ReprocessDialog
        recordingId={recording.id}
        isOpen={retrying && retryable}
        onClose={() => setRetrying(false)}
        currentMaxSpeakers={recording.max_speakers ?? null}
        currentTranscriptionLanguage={recording.transcription_language ?? null}
        failed
        // A failed reprocess keeps the transcript it would have replaced,
        // and a retry replaces it, as it does a transcript a run published
        // before failing. The live lines a failed first pass left stay
        // through the retry (#1274).
        hasTranscript={recording.transcript?.retry_keeps_lines !== true &&
          (hasLines || Boolean(recording.transcript?.text))}
      />
      {/* A note from the live note box that never saved, or text left in it,
          outlives processing: listed here until saved or discarded. */}
      <RecordingUnsavedNotes
        recordingId={recording.id}
        // With no lines to show a note on its line, every kind is listed here.
        kinds={hasLines ? LISTED_NOTES : undefined}
        // Files show on their notes' lines, where there are lines.
        listUploads={!hasLines}
        composerOwnsDraft={inFlightContent !== undefined}
        readEndMs={readEndMs}
        onEmptied={focusSection}
        className="relative mx-4 mt-4 max-h-[40%] shrink-0 overflow-y-auto border-b border-surface-divider pb-3"
      />
      {!transcriptLoading && (transcriptSegments.length > 0 || notes.length > 0 || liveTranscript) ? (
        <div className="min-h-0 flex-1">
          <TranscriptView
            live={live}
            readOnly={readOnly}
            emptyStateTitle={failure ? "" : transcriptStatus === "completed"
              ? "No speech was detected in this recording." : waitingText}
            recordingId={recording.id}
            segments={transcriptSegments}
            currentTime={currentTime}
            onPlaySegment={onPlaySegment}
            isPlaying={isPlaying}
            onPause={onPause}
            onResume={onResume}
            speakerMap={speakerMap}
            speakers={liveTranscript?.speakers ?? recording.speakers ?? NO_SPEAKERS}
            globalSpeakers={globalSpeakers}
            onRenameSpeaker={(label, name) => !readOnly && onRenameSpeaker(label, name)}
            onUpdateSegmentSpeaker={(segment, assignment) => !readOnly && onUpdateSegmentSpeaker(segment, assignment)}
            onReviewSpeakerName={reviewSpeakerName}
            onUpdateSegmentText={(segment, text) => !readOnly && onUpdateSegmentText(segment, text)}
            onSplitSegment={liveLineHandlers.split}
            onSetLineBackground={canSetBackground ? setLineBackground : undefined}
            onFindAndReplace={onFindAndReplace}
            speakerColors={speakerColors}
            onUndo={onUndo}
            onRedo={onRedo}
            canUndo={!readOnly && canUndo}
            canRedo={!readOnly && canRedo}
            onExport={onExport}
            disableSegmentPlayback={!canPlayback}
            disableExport={!canExport}
            onActiveEditUtteranceChange={onActiveEditUtteranceChange}
            pendingRemoteUtteranceIds={deferredTranscriptUtteranceIds}
            timelineNotes={notes}
            // Viewers read the notes but cannot add, change or move them.
            onAddNote={canEditNotes ? addNote : undefined}
            onRetryNote={outbox.retry}
            onDiscardNote={discardNote}
            onEditNote={canEditNotes ? editNote : undefined}
            onDeleteNote={canEditNotes ? deleteNote : undefined}
            onMoveNote={canEditNotes && (!liveTranscript || transcriptSegments.some((segment) => segment.settling_required)) ? moveNote : undefined}
          />
        </div>
      ) : (
        <div className="flex min-h-0 flex-1 flex-col items-center justify-center p-6 text-center space-y-4">
          {!transcriptIsAuthoritative && recording.transcript?.text ? (
            <>
              <div className="p-4 rounded-lg bg-surface-inset border border-surface-border max-w-md">
                <p className="text-lg font-medium text-contrast-muted">
                  {recording.transcript.text.replace(/[\[\]]/g, "")}
                </p>
              </div>
              {failure ? null : (
                <p className="text-sm text-contrast-helper">
                  The audio file was processed, but no speech segments were
                  generated.
                </p>
              )}
            </>
          ) : failure && !transcriptLoading ? null : transcriptStatus === "completed" && !transcriptLoading ? (
            // Transcription finished and heard nothing: a result, not a wait.
            <p className="text-contrast-helper italic">
              No speech was detected in this recording.
            </p>
          ) : (
            <p className="text-contrast-helper italic">
              {waitingText}
            </p>
          )}
        </div>
      )}
      {/* Inset like the transcript above it, so the box's focus rings are not
          clipped, and clear of the phone's floating chat button. */}
      {inFlightContent ? <div data-testid="note-box-region"
        className="relative max-h-[50%] shrink-0 overflow-y-auto pb-2 pl-2 pr-clear-floating-2 md:pl-4 md:pr-clear-floating-4">
        {inFlightContent}
      </div> : null}
    </div>
  );
}
