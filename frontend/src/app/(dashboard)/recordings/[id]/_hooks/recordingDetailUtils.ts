import { isLiveCaptureInProgress } from "@/lib/liveCapture";
import { Recording, RecordingStatus, TimelineNote, TranscriptSegment } from "@/types";
import type {
  RollingSpeakerCorrectionHistory,
  TranscriptSegmentChange,
} from "@/lib/transcriptSegments";

export const isDemoRecording = (recording: Recording) =>
  recording.name === "Welcome to Nojoin";

export const isRecordingInFlight = (recording: Recording | null | undefined) =>
  recording?.status === RecordingStatus.PAUSED ||
  recording?.status === RecordingStatus.UPLOADING ||
  recording?.status === RecordingStatus.PROCESSING ||
  recording?.status === RecordingStatus.QUEUED;

/**
 * Whether a listening tab can play an in-flight recording: a capture snapshot
 * is advertised, or the capture's final audio exists already. Finalise makes
 * the proxy beside processing, so it is usually ready while the meeting still
 * reads queued or processing, and the server then stops advertising the
 * snapshot. A finished meeting being reprocessed (not discardable) keeps its
 * player hidden as before.
 */
export const hasInFlightPlayback = (recording: Recording) =>
  (recording.capture_playback_sequence ?? -1) >= 0 ||
  (recording.has_proxy === true && recording.discardable === true);

/**
 * Whether an in-flight recording has lines for the live feed to read: a
 * capture's, from its start until its transcript publishes, or a finished
 * transcript that a later step (speaker inference, notes) runs over. An import
 * has no transcript until processing makes one, and the utterances read
 * answers 404 until then; a reprocess resets its transcript to pending. Neither
 * has lines before its run publishes (#835), except those a reprocess keeps.
 *
 * Only capture start creates a transcript as "processing"
 * (`routes_batch_init.py`), and only a finished run sets "completed".
 * A settled meeting's reprocess keeps its settled lines, flagged by the server's `settling_required`.
 * A retry keeps the live lines of a first pass that failed before publishing,
 * flagged by the server's `retry_keeps_lines` from the moment it starts (#1274).
 */
export const hasInFlightTranscriptFeed = (recording: Recording | null | undefined) =>
  isLiveCaptureInProgress(recording) ||
  recording?.transcript?.transcript_status === "processing" ||
  recording?.transcript?.transcript_status === "completed" ||
  recording?.transcript?.settling_required === true ||
  recording?.transcript?.retry_keeps_lines === true;

// Processed, with audio a proxy can be made from, and no proxy yet.
const isWaitingForProxy = (recording: Recording) =>
  recording.status === RecordingStatus.PROCESSED &&
  recording.has_proxy === false &&
  recording.has_audio !== false &&
  !isDemoRecording(recording);

/**
 * A settled recording with neither its audio nor a proxy on disk. That is
 * usually final, except during a restore: it commits the recording rows first
 * and moves their audio into place afterwards.
 */
export const isAudioUnavailable = (recording: Recording) =>
  recording.has_audio === false &&
  !isRecordingInFlight(recording) &&
  !isDemoRecording(recording);

export const shouldPollRecordingUpdates = (recording: Recording) =>
  recording.status === RecordingStatus.PROCESSING ||
  recording.status === RecordingStatus.UPLOADING ||
  recording.status === RecordingStatus.PAUSED ||
  recording.status === RecordingStatus.QUEUED ||
  recording.transcript?.notes_status === "generating" ||
  recording.transcript?.meeting_edge_status === "updating" ||
  isWaitingForProxy(recording);

/** How often a page with unavailable audio checks whether it has arrived. */
export const AUDIO_RECHECK_INTERVAL_MS = 15_000;

/**
 * How long a page keeps checking. A restore moves the audio into place seconds
 * after it commits the rows, so audio still missing after this is gone, and
 * each check re-reads the whole recording.
 */
export const AUDIO_RECHECK_WINDOW_MS = 10 * 60_000;

/**
 * Whether a note's file switched on is still being read. The detail read's
 * notes signature changes when its parse ends, so the page polls until then.
 */
export const noteFilesBeingRead = (notes: readonly TimelineNote[] | null): boolean =>
  !!notes?.some(
    ({ attachment }) =>
      attachment?.use_in_notes &&
      !attachment.awaits_stop &&
      (attachment.status === "PENDING" || attachment.status === "PROCESSING"),
  );

/**
 * How often the detail page re-reads the recording, or null when nothing on
 * it can change by itself. Unavailable audio is re-checked slowly for a while,
 * so a page opened while a restore is still moving files into place recovers
 * without a reload. `audioUnavailableForMs` is how long the page has seen the
 * audio as unavailable; `filesBeingRead` keeps it reading while a note's
 * file is parsed (`noteFilesBeingRead`).
 */
export const recordingPollIntervalMs = (
  recording: Recording,
  audioUnavailableForMs = 0,
  filesBeingRead = false,
): number | null => {
  if (shouldPollRecordingUpdates(recording) || filesBeingRead) {
    return recording.status === RecordingStatus.UPLOADING ||
      recording.status === RecordingStatus.PAUSED ||
      isWaitingForProxy(recording)
      ? 1000
      : 3000;
  }
  return isAudioUnavailable(recording) &&
    audioUnavailableForMs < AUDIO_RECHECK_WINDOW_MS
    ? AUDIO_RECHECK_INTERVAL_MS
    : null;
};

const meetingEdgeSignature = (recording: Recording) =>
  JSON.stringify({
    focus: recording.transcript?.meeting_edge_focus ?? null,
    status: recording.transcript?.meeting_edge_status ?? null,
    error: recording.transcript?.meeting_edge_error_message ?? null,
    payload: recording.transcript?.meeting_edge_payload ?? null,
  });

// A notice's message counts down to its retry, so only what it is counts here.
const liveAiNoticesSignature = (recording: Recording) =>
  JSON.stringify((recording.live_ai_notices ?? []).map(({ id, action }) => [id, action]));

/** Whether a polled copy of the recording differs in anything the page shows. */
/**
 * Whether a failed poll means the recording is gone. A 404 does, except while
 * this tab's session cannot be used: tabs share the session cookie, so after a
 * sign-in as another account in another tab, a recording that still exists is
 * refused as a 404 until its owner signs back in (issue #502).
 */
export const pollFailureMeansRemoved = (status: number | null, sessionUsable: boolean) =>
  sessionUsable && status === 404;

/** What a 404 for the page's recording turned out to mean. */
export type NotFoundMeaning =
  | { kind: "removed" }
  | { kind: "signed-in-elsewhere"; username: string };

/**
 * What a 404 for the page's recording says, once the server has named the
 * account the browser is signed in as (`whoIsSignedIn`, which tells the
 * session only where sign-in is held). Tabs share the session cookie, so
 * after a sign-in as another account in another tab, this tab's requests go
 * out as that account, and a recording that still exists answers 404 (issue
 * #583). Only for `account`, the account that first loaded the recording,
 * does a 404 mean it is gone.
 *
 * - "removed": the recording is gone.
 * - "signed-in-elsewhere": the browser is `username`'s now.
 * - null: nothing to act on. `/users/me` failed; or sign-in is held in place
 *   (`signInHeld`, read once the answer is in), and its dialog has opened
 *   instead; or the page never learnt its account, so it can't tell, and
 *   stays rather than claim a removal.
 */
export const notFoundMeans = async (
  account: number | null,
  whoIsSignedIn: () => Promise<{ id: number; username: string }>,
  signInHeld: () => boolean,
): Promise<NotFoundMeaning | null> => {
  let signedIn: { id: number; username: string };
  try {
    signedIn = await whoIsSignedIn();
  } catch {
    return null;
  }
  if (account === null) return null;
  if (signedIn.id === account) return { kind: "removed" };
  return signInHeld() ? null : { kind: "signed-in-elsewhere", username: signedIn.username };
};

export const hasPolledRecordingChanged = (current: Recording, polled: Recording) =>
  polled.name !== current.name ||
  polled.gist !== current.gist ||
  !!polled.gist_live !== !!current.gist_live ||
  polled.status !== current.status ||
  !!polled.previous_publication_available !== !!current.previous_publication_available ||
  !!polled.reprocess_publication_complete !== !!current.reprocess_publication_complete ||
  polled.client_status !== current.client_status ||
  polled.processing_step !== current.processing_step ||
  polled.upload_progress !== current.upload_progress ||
  polled.processing_progress !== current.processing_progress ||
  polled.processing_eta_seconds !== current.processing_eta_seconds ||
  polled.processing_eta_learning !== current.processing_eta_learning ||
  polled.processing_eta_sample_size !== current.processing_eta_sample_size ||
  !!polled.discardable !== !!current.discardable ||
  polled.has_proxy !== current.has_proxy ||
  polled.capture_playback_sequence !== current.capture_playback_sequence ||
  polled.has_audio !== current.has_audio ||
  // The live Max Speakers field follows it, so a cap set here or in another
  // tab survives the field remounting (#871).
  polled.max_speakers !== current.max_speakers ||
  // Whether the live feed has anything to read (hasInFlightTranscriptFeed).
  polled.transcript?.transcript_status !== current.transcript?.transcript_status ||
  polled.transcript?.settling_required !== current.transcript?.settling_required ||
  !!polled.transcript?.retry_keeps_lines !== !!current.transcript?.retry_keeps_lines ||
  polled.transcript?.notes_status !== current.transcript?.notes_status ||
  polled.transcript?.notes_run_id !== current.transcript?.notes_run_id ||
  polled.transcript?.notes_progress !== current.transcript?.notes_progress ||
  polled.transcript?.notes !== current.transcript?.notes ||
  // Changes with the notes list, which the page then fetches.
  polled.timeline_notes_list_signature !== current.timeline_notes_list_signature ||
  meetingEdgeSignature(polled) !== meetingEdgeSignature(current) ||
  liveAiNoticesSignature(polled) !== liveAiNoticesSignature(current) ||
  JSON.stringify(polled.speakers) !== JSON.stringify(current.speakers);

/**
 * `read` carrying the transcript change counter of `shown`, the page's copy of
 * the same recording. The page's counter is the one its transcript has caught
 * up with, and the idle poll loads the transcript once the server's moves past
 * it, so a read stored without loading the transcript keeps the page's.
 */
export const keepTranscriptCounter = (read: Recording, shown: Recording | null): Recording =>
  read.transcript && shown?.id === read.id &&
  read.transcript.change_sequence !== shown.transcript?.change_sequence
    ? { ...read, transcript: { ...read.transcript, change_sequence: shown.transcript?.change_sequence } }
    : read;

/** Narrower than this, the side column truncates its open tab's label and Chat wraps every few words. */
const SIDE_COLUMN_OPENING_PX = 320;
/** The most of the page the side column opens at, so the transcript keeps the larger part. */
const SIDE_COLUMN_OPENING_MAX = 35;

/**
 * The share of the page, in percent, the desktop side column opens at: the
 * density's usual share, raised on a narrow page until the column is 20rem
 * wide, and never past 35%. Only a layout the panels have not saved yet opens
 * at it; one already saved, or resized by hand, keeps its own (#841).
 */
export const sideColumnOpeningSize = (pageWidthPx: number, isCompact: boolean): number => {
  const share = isCompact ? 22 : 25;
  if (!(pageWidthPx > 0)) return share;
  const fits = Math.ceil((SIDE_COLUMN_OPENING_PX / pageWidthPx) * 100);
  return Math.min(Math.max(share, fits), SIDE_COLUMN_OPENING_MAX);
};

export const getAutoSpeakerReplacementName = (speakerName: string) => {
  const trimmedName = speakerName.trim();
  const nameParts = trimmedName.split(/\s+/).filter(Boolean);

  if (nameParts.length > 1) {
    return nameParts[0];
  }

  return trimmedName;
};

export interface TranscriptHistoryItem {
  patches: TranscriptSegmentChange[];
  description: string;
  rollingSpeakerCorrection?: RollingSpeakerCorrectionHistory;
}

export const cloneTranscriptSegments = (
  segments: TranscriptSegment[],
): TranscriptSegment[] => {
  return JSON.parse(JSON.stringify(segments)) as TranscriptSegment[];
};
