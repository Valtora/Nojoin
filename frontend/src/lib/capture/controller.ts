import { AxiosError } from "axios";

import {
  discardRecordingCapture,
  finalizeRecordingCapture,
  getRecording,
  getUnfinishedCaptures,
  getUserMe,
  initRecording,
  isActiveRecordingConflictDetail,
  isCaptureClosedError,
  isCaptureEndedError,
  pauseRecordingCapture,
  reportRecordingCaptureSources,
  resumeRecordingCapture,
} from "@/lib/api";
import { useConnectivityStore } from "@/lib/connectivity/monitor";
import { isReachable } from "@/lib/connectivity/reducer";
import { useNotificationStore } from "@/lib/notificationStore";
import { isLiveCaptureInProgress } from "@/lib/liveCapture";
import { dispatchRecordingRemoved } from "@/lib/recordingEvents";
import { getErrorStatus } from "@/lib/errors";
import { isLegalAcceptanceRefusal, legalRefusalMessage } from "@/lib/legalAcceptance";
import {
  holdSignInInPlace,
  noteSignedIn,
  retryAfterSignIn,
  useSessionStore,
} from "@/lib/session";
import { RecordingStatus, type Recording, type RecordingId } from "@/types";

import { holdCaptureLock, isCaptureHeldInThisBrowser } from "./captureLock";
import {
  findAttentionRecordings,
  reclaimableCapture,
  selectRecoveryOffer,
  type RecoveryRequest,
} from "./recovery";
import { detectCaptureSupport } from "./featureDetect";
import {
  createLeftOutAudioStore,
  describeAudioLength,
  offerLeftOutAudio,
  type LeftOutAudioStore,
} from "./leftOutAudio";
import { CaptureLifecycle, sendPauseBeacon } from "./lifecycle";
import {
  LoopbackDeviceError,
  loopbackDeviceEnded,
  reconnectLoopbackDevice,
} from "./loopbackDevice";
import { createCaptureMixer, type CaptureMixer } from "./mixer";
import { FLAC_MIME_TYPE } from "./pcm/flacEncoder";
import { joinFlacSegments } from "./pcm/flacJoin";
import { pickCaptureSource, PickSourceError, type PickedCaptureSources } from "./pickSource";
import {
  assertMicrophoneResumeCurrent,
  reconnectPausedMicrophone,
  releasePausedMicrophone,
  type PausedMicrophoneRuntime,
} from "./pausedMicrophone";
import {
  CAPTURE_SEGMENT_SECONDS,
  createBrowserRecorder,
  type BrowserRecorder,
  type RecorderStallInfo,
} from "./recorder";
import {
  contiguousSegmentsAfter,
  createSegmentStore,
  storedSegmentEpoch,
  type SegmentStore,
  type StoredSegment,
} from "./segmentStore";
import {
  audioContextSampleRate,
  buildCaptureSourceReportPayload,
  describeReopenedSources,
  logCaptureSourceReport,
  SOURCES_PICKED_AFRESH,
  type CaptureSourceReportPayload,
  type CaptureSourceReportSnapshot,
  type ReopenedCaptureSource,
} from "./sourceReport";
import {
  AudioNotStartedError,
  CaptureResumeSupersededError,
  clearPausedCaptureContext,
  DEFAULT_CAPTURE_LEVELS,
  effectiveCaptureMode,
  type CaptureCoverageCause,
  type CaptureCoverageWarning,
  type CaptureMode,
  type CaptureSettings,
  type CaptureSourceChoice,
  type CaptureStartMode,
  type CaptureState,
  type CaptureStopStage,
  type PausedCaptureContext,
  type StartCaptureResponse,
  type StartCaptureResult,
  readCaptureSettings,
  readPausedCaptureContext,
  writeCaptureSettings,
  writePausedCaptureContext,
} from "./shared";
import { createSegmentUploader, type SegmentUploader } from "./uploader";
import { createCaptureWakeLock, type CaptureWakeLock } from "./wakeLock";
import { createWaveformMonitor, type WaveformMonitor } from "./waveform";

type StateListener = (state: CaptureState) => void;

interface ActiveRuntime extends PausedMicrophoneRuntime {
  recordingId: RecordingId;
  /**
   * The capture epoch this tab holds, from init or resume. Every request it
   * makes for its capture carries it, and the server refuses them once the
   * capture is resumed in another tab or on another device (issue #570).
   */
  epoch: number;
  /** The account the capture belongs to, when the page knew it at the start. */
  ownerId?: number;
  sources: PickedCaptureSources;
  captureReport: CaptureSourceReportSnapshot;
  mixer: CaptureMixer;
  recorder: BrowserRecorder;
  uploader: SegmentUploader;
  waveform: WaveformMonitor;
  displayTracksCleanup?: () => void;
  /** Stops listening for the audio device's input ending (issue #793). */
  loopbackTracksCleanup?: () => void;
  mediaReleased?: boolean;
  /** Tells other tabs of this browser that this capture is live. */
  releaseCaptureLock: () => void;
}

/**
 * A pause this tab has made that the server has not received.
 *
 * The recorder pauses at once. Until the server is told, it holds the capture
 * as uploading and, after two minutes, offers it to other tabs and devices as
 * interrupted, so the pause is sent when the API next answers and before any
 * resume. It carries this tab's epoch, so it is refused rather than pausing a
 * capture someone has resumed elsewhere meanwhile.
 */
interface UnconfirmedPause {
  recordingId: RecordingId;
  /** When the last attempt failed. Only a later answer from the API retries it. */
  failedAt: number;
  /** Attempts that have failed in a row, which set how long the next one waits. */
  failures: number;
}

const owePause = (recordingId: RecordingId): UnconfirmedPause => ({
  recordingId,
  failedAt: Number.NEGATIVE_INFINITY,
  failures: 0,
});

/**
 * How long after a failed attempt the owed pause waits before it is sent again,
 * once the API has answered since.
 *
 * The first retry goes on the first answer, which after an outage is the moment
 * the API is back. Later ones back off, doubling from 2 s to 30 s: when only the
 * pause fails while everything else gets through, a blocked path or a broken
 * proxy say, each failure brings a connectivity probe forward and its answer
 * would otherwise send the pause again about twice a second (issue #599).
 */
const OWED_PAUSE_RETRY_FIRST_BACKOFF_MS = 2_000;

const OWED_PAUSE_RETRY_MAX_BACKOFF_MS = 30_000;

const owedPauseRetryDelayMs = (failures: number) =>
  failures <= 1
    ? 0
    : Math.min(
        OWED_PAUSE_RETRY_MAX_BACKOFF_MS,
        OWED_PAUSE_RETRY_FIRST_BACKOFF_MS * 2 ** (failures - 2),
      );

/**
 * Length of one recorded segment. Exact rather than nominal: the recorder cuts
 * segments by counting frames, so only a segment ended by a pause or a stop is
 * shorter.
 */
const CAPTURE_TIMESLICE_SECONDS = CAPTURE_SEGMENT_SECONDS;

const EMPTY_UPLOAD_QUEUE = { segments: 0, seconds: 0 };

/**
 * Seconds recorded through `lastSequence`: each segment's real length where
 * `lengths` has it, else the full timeslice. A pause or stop ends its segment
 * early, so counting every segment as a full one overstates the time by up to
 * a timeslice a pause (#881).
 */
const recordedSecondsThrough = (
  lastSequence: number,
  lengths: ReadonlyMap<number, number> = new Map(),
) => {
  let seconds = 0;
  for (let sequence = 0; sequence <= lastSequence; sequence += 1) {
    seconds += lengths.get(sequence) ?? CAPTURE_TIMESLICE_SECONDS;
  }
  return seconds;
};

const FINALIZE_UPLOAD_IN_PROGRESS_DETAIL =
  "Recording upload is still in progress; finalize after all segment uploads complete.";

const FINALIZE_RETRY_DELAYS_MS = [
  250,
  500,
  1_000,
  1_500,
  2_500,
  4_000,
  6_000,
  8_000,
  10_000,
  12_000,
  15_000,
];

const wait = (ms: number) =>
  new Promise((resolve) => {
    setTimeout(resolve, ms);
  });

/** Bound on each pre-finalize stop stage, so none of them can hang finalize. */
const RECORDER_STOP_TIMEOUT_MS = 8_000;

const UPLOAD_FLUSH_TIMEOUT_MS = 60_000;

/** How long Resume waits for a suspended or interrupted audio context. */
const AUDIO_CONTEXT_RESUME_TIMEOUT_MS = 2_000;

const AUDIO_CONTEXT_NOT_RUNNING_MESSAGE =
  "The browser has not restarted audio capture, so the recording is still paused. End any call or other app using audio, return to this tab, then choose Resume again.";

/** Start's words when the browser does not start audio for a new capture (issue #924). */
const AUDIO_NOT_STARTED_MESSAGE =
  "The browser did not start audio, so the meeting was not started. Select Start Meeting to try again. If it keeps happening, check that this device can play sound, or use another browser.";

/** The same for a Resume after a reload, which leaves the recording paused. */
const AUDIO_NOT_STARTED_ON_RESUME_MESSAGE =
  "The browser did not start audio, so the recording is still paused. Choose Resume to try again. If it keeps happening, check that this device can play sound, or choose Stop and process to keep what was recorded.";

/**
 * Coverage thresholds. Both must be exceeded, so the ordinary few seconds of
 * trailing segment latency stays quiet.
 *
 * The ratio is low because the figure it judges cannot invent a shortfall: the
 * backend's captured-audio total runs slightly high, so a healthy recording
 * reports zero missing rather than a small positive number. A higher tolerance
 * only hides real losses: four minutes missing from an 81-minute meeting is 5%,
 * and worth saying.
 */
const COVERAGE_WARNING_MIN_MISSING_SECONDS = 60;

const COVERAGE_WARNING_MIN_RATIO = 0.02;

const COVERAGE_WARNING_INTERVAL_MS = 5 * 60_000;

/**
 * How much further a dismissed shortfall must grow before the warning returns.
 * Enough that ordinary drift cannot undo a dismissal, small enough that a
 * genuinely worsening problem is not silenced for the rest of the meeting.
 */
const COVERAGE_WARNING_REARM_SECONDS = 60;

/**
 * How often to ask the backend how much audio it holds.
 *
 * Only the server knows: it is the one that decodes each segment. Far cheaper
 * than the segment uploads happening alongside it, and slow enough that a
 * shortfall is reported in tens of seconds rather than instantly, which is the
 * right trade for a warning about minutes of lost audio.
 */
const COVERAGE_POLL_INTERVAL_MS = 15_000;

/**
 * How long an outage keeps explaining a shortfall after the server answers
 * again.
 *
 * A shortfall is noticed by a poll that runs every 15 seconds, and it persists
 * while the upload queue drains, so by the time the warning is raised the
 * backend is usually reachable once more. Classifying on the live status alone
 * would report `unknown` for exactly the case the classification exists to
 * name, and send the user to check their tab and connection for a two-minute
 * stall on the server.
 */
const COVERAGE_RECENT_OUTAGE_MS = 5 * 60_000;

/**
 * How often a tab with no capture of its own looks again at the user's
 * unfinished captures while one exists.
 *
 * A capture whose tab closed without pausing it becomes something to offer
 * only once the server judges it stalled, two minutes after its last upload,
 * and a decision offered here goes stale when another tab or device acts on
 * it. Looking again keeps the resume-or-discard dialog in step with both,
 * without a reload (issue #519).
 */
const CAPTURE_RECHECK_INTERVAL_MS = 30_000;

/**
 * A 404 for this tab's capture once `/users/me` has named the capture's own
 * account and the recording still answers 404: it was discarded elsewhere
 * (issue #602). A 404 alone can mean the browser is signed in as another
 * account, which must wait for the owner rather than stand down.
 */
class CaptureDiscardedError extends Error {
  constructor() {
    super("This recording was discarded in another tab or on another device.");
    this.name = "CaptureDiscardedError";
  }
}

/** Whether the capture has ended for this tab: taken over, stopped or discarded. */
const isEndedForThisTab = (error: unknown) =>
  isCaptureEndedError(error) || error instanceof CaptureDiscardedError;

/**
 * What a tab says once the server refuses it because its capture ended for it:
 * resumed elsewhere, stopped or discarded. `capturing` is false for a tab that
 * acted on a recovery offer with no capture of its own, such as Stop or
 * Discard in the resume-or-discard dialog.
 */
const endedElsewhereMessage = (error: unknown, queuedSeconds: number, capturing = true) =>
  (isCaptureClosedError(error)
    ? "This recording has already been stopped and sent for processing" +
      (capturing ? ", so this tab is no longer recording it." : ".")
    : error instanceof CaptureDiscardedError
      ? "This recording was discarded in another tab or on another device" +
        (capturing ? ", so this tab is no longer recording it." : ".")
      : capturing
        ? "This recording continued in another tab or on another device, so this " +
          "tab has stopped recording it."
        : "This recording continued in another tab or on another device, so it " +
          "was left as it is. Finish it there.") +
  (queuedSeconds > 0
    ? ` About ${describeAudioLength(queuedSeconds)} of audio this tab recorded ` +
      "had not uploaded and is not in the recording."
    : "");

/**
 * The epoch under which audio this browser kept continues the capture.
 *
 * A tab resuming its own capture keeps its epoch. A takeover is issued the
 * next one, and only audio kept under the epoch just before it follows what the
 * server holds: anything older was queued by a tab whose capture someone else
 * then carried on, and would land out of order.
 */
const continuingEpoch = (
  response: { capture_epoch: number },
  heldEpoch: number | undefined,
) => heldEpoch ?? response.capture_epoch - 1;

/**
 * Whether the API itself answered a failed request, as opposed to the request
 * being lost or a gateway answering for an API that is down. The same split
 * the API client reports to the connectivity monitor.
 */
const answeredByServer = (error: unknown) => {
  if (!(error instanceof AxiosError) || !error.response) {
    return false;
  }
  const status = error.response.status;
  return status !== 502 && status !== 503 && status !== 504;
};

/** The account this page is signed in as, once the server has said. */
const signedInAccountId = () => useSessionStore.getState().userId ?? undefined;

/**
 * Whether the server's copy of a recording takes no more capture audio. An
 * unknown status counts as unfinished, so kept audio is never cleared on a
 * guess.
 */
const isFinishedCapture = (recording: Pick<Recording, "status">) =>
  recording.status !== undefined &&
  recording.status !== RecordingStatus.UPLOADING &&
  recording.status !== RecordingStatus.PAUSED;

const withStageTimeout = async <T>(
  stage: CaptureStopStage,
  operation: Promise<T>,
  timeoutMs: number,
): Promise<T | null> => {
  let timeoutId: ReturnType<typeof setTimeout> | null = null;
  const expired = Symbol("expired");
  const timeout = new Promise<typeof expired>((resolve) => {
    timeoutId = setTimeout(() => resolve(expired), timeoutMs);
  });

  try {
    const result = await Promise.race([operation, timeout]);
    if (result === expired) {
      console.warn(`[capture] stop stage "${stage}" timed out after ${timeoutMs}ms`);
      return null;
    }
    return result;
  } finally {
    if (timeoutId) {
      clearTimeout(timeoutId);
    }
  }
};

const formatCaptureError = (error: unknown) => {
  if (error instanceof PickSourceError) {
    return error.message;
  }

  if (error instanceof AxiosError) {
    const detail = error.response?.data?.detail;
    if (typeof detail === "string") {
      return detail;
    }
    if (detail && typeof detail.message === "string") {
      return detail.message;
    }
    if (typeof error.message === "string") {
      return error.message;
    }
  }

  if (error && typeof error === "object" && "message" in error && typeof error.message === "string") {
    return error.message;
  }

  if (error instanceof Error) {
    return error.message;
  }

  return error ? String(error) : "The browser capture flow failed unexpectedly.";
};

const UNSUPPORTED_MESSAGE =
  "This browser does not support the capture APIs required for recording.";

// Records from the source asked for, else the meeting's own after a reload,
// else Recording source in Settings, which may be to ask. A source the browser
// cannot offer records the microphone: system audio or Ask each time outside
// desktop Chromium, and an audio device on a phone (issue #793).
const resolveCaptureMode = (
  support: CaptureState["support"],
  settings: CaptureSettings,
  ...preferred: (CaptureMode | undefined)[]
): CaptureStartMode =>
  effectiveCaptureMode(
    support,
    preferred.find((mode) => mode !== undefined) ?? settings.startMode,
  );

/** The warning shown, until dismissed, when the audio device's input ends mid-recording. */
const LOOPBACK_ENDED_MESSAGE =
  "The audio device stopped, so Nojoin paused the recording. Everything recorded so far is kept. " +
  "Reconnect the device, or choose another in Settings > Recording, then select Resume.";

/**
 * What to ask after a share that did not start a capture, or null for a
 * failure that is reported as an error instead. Under Ask each time a Cancel
 * goes back to the chooser.
 */
const sourceChoiceAfter = (
  error: unknown,
  settings: CaptureSettings,
): Pick<CaptureSourceChoice, "reason" | "displaySurface"> | null => {
  if (!(error instanceof PickSourceError)) return null;
  switch (error.code) {
    case "display_cancelled":
      return { reason: settings.startMode === "ask" ? "ask" : "cancelled" };
    case "display_denied":
      return { reason: "refused" };
    case "missing_display_audio":
      return { reason: "no_audio", displaySurface: error.displaySurface };
    case "loopback_device_unset":
      return { reason: "device_unset" };
    case "loopback_device_unavailable":
      return { reason: "device_unavailable" };
    default:
      return null;
  }
};

/** The discard reason the server logs for a Start that asked again. */
const SOURCE_CHOICE_DISCARD_REASONS: Record<CaptureSourceChoice["reason"], string> = {
  ask: "display_picker_cancelled",
  cancelled: "display_picker_cancelled",
  refused: "display_capture_refused",
  no_audio: "display_audio_missing",
  device_unset: "loopback_device_unset",
  device_unavailable: "loopback_device_unavailable",
};

export class CaptureController {
  private state: CaptureState;

  private readonly listeners = new Set<StateListener>();

  private runtime: ActiveRuntime | null = null;

  private readonly lifecycle: CaptureLifecycle;

  private elapsedTimerId: ReturnType<typeof setInterval> | null = null;

  private elapsedTimerBaseSeconds = 0;

  private elapsedTimerStartedAt = 0;

  /**
   * The length of each segment this tab recorded or restored, by sequence, for
   * `segmentLengthsOf`. Segments recorded before a reload or in another tab
   * are not here, since only the server holds their lengths, so they count as
   * full timeslices.
   */
  private readonly segmentLengths = new Map<number, number>();

  private segmentLengthsOf: RecordingId | null = null;

  private lastCoverageNotifiedAt = 0;

  private coveragePollTimerId: ReturnType<typeof setInterval> | null = null;

  /** Server-reported captured audio; null until the first poll succeeds. */
  private capturedAudioSeconds: number | null = null;

  /**
   * Whether the browser has been seen to stop feeding the recorder during this
   * capture. Latched rather than momentary: a freeze is reported once, but the
   * shortfall it caused persists for the rest of the meeting and should keep
   * being attributed to it.
   */
  private sawCaptureFreeze = false;

  /** When the backend was last seen to be unreachable, for the classifier. */
  private lastUnreachableAt: number | null = null;

  private readonly wakeLock: CaptureWakeLock = createCaptureWakeLock();

  private readonly segmentStore: SegmentStore = createSegmentStore();

  /** Audio left out of its recording, kept for its owner to download (issue #605). */
  private readonly leftOutAudio: LeftOutAudioStore = createLeftOutAudioStore();

  /**
   * Recordings whose kept audio is being set aside to download, so a check
   * for finished captures leaves it alone and a resume reads the store after.
   */
  private readonly settingAside = new Map<RecordingId, Promise<unknown>>();

  /** Offers of left-out audio closed on this page. They return on the next. */
  private readonly closedLeftOutOffers = new Set<string>();

  private captureRecheckTimerId: ReturnType<typeof setInterval> | null = null;

  /** Whether kept audio is being checked against the server, so one check runs. */
  private checkingKeptAudio = false;

  /**
   * Recordings this page has already asked the server about without a clear
   * answer: a 404 for audio kept without its owner, or while signed in as
   * another account. Asked again on the next page load, not every 30 seconds.
   */
  private readonly keptAudioUndecided = new Set<RecordingId>();

  /**
   * Bumped by every user action on a capture, so a check that was already in
   * flight cannot put back a recording the action has just resolved.
   */
  private captureActionTicket = 0;
  /** The tickets under which a Start is asking about the capture this tab holds. */
  private readonly startsAsking = new Set<number>();

  private navigationTicket = 0;

  /**
   * The capture action ticket at which the user put the recovery offer away
   * (`putAwayOfferId`). Until their next action, or a navigation, checks leave
   * this tab's own paused capture alone too, which they otherwise always offer.
   */
  private offerPutAwayAt: number | null = null;

  private unconfirmedPause: UnconfirmedPause | null = null;

  /** The attempt to send the unconfirmed pause under way, so only one runs. */
  private serverPauseAttempt: Promise<unknown> | null = null;

  private stopWatchingForServer: (() => void) | null = null;

  /** The owed pause's next attempt, held back until its delay has passed. */
  private owedPauseRetryTimerId: ReturnType<typeof setTimeout> | null = null;

  /** A live Resume in flight. A second request shares its outcome. */
  private pendingResume: Promise<StartCaptureResult | null> | null = null;

  constructor() {
    const pausedContext = readPausedCaptureContext();
    this.state = {
      status: pausedContext ? "paused" : "idle",
      support: detectCaptureSupport(),
      levels: DEFAULT_CAPTURE_LEVELS,
      error: null,
      lastSequence: pausedContext?.lastSequence ?? -1,
      elapsedSeconds: recordedSecondsThrough(pausedContext?.lastSequence ?? -1),
      recordingId: pausedContext?.recordingId ?? null,
      pausedRecording: null,
      putAwayOfferId: null,
      attentionRecordings: [],
      runtimeActive: false,
      ownedRecordingId: null,
      settings: readCaptureSettings(),
      finalizeRetry: null,
      stopStage: null,
      coverageWarning: null,
      coverageWarningDismissedAt: null,
      uploadQueue: EMPTY_UPLOAD_QUEUE,
      sourceChoice: null,
    };

    this.lifecycle = new CaptureLifecycle({
      getRecordingId: () => this.state.recordingId,
      shouldGuardExit: () => Boolean(this.runtime),
      onGuardedExit: (request) => this.handleGuardedExit(request),
      onPageResume: () => this.handlePageResume(),
    });
  }

  getState = () => this.state;

  /** Includes a failed stop's retained runtime, even after its media is released. */
  getOwnedRecordingId = () => this.runtime?.recordingId ?? null;

  /** Exactly one recovery check per recording-page entry, never on later polls. */
  openRecording = async (recordingId: RecordingId | null) => {
    const ticket = ++this.navigationTicket;
    // No offer over this tab's own capture action (notably a permission prompt
    // during Resume); that action looks again itself when it ends. What a failed
    // Stop left is offered again on its own page, like any other.
    const owned = this.getOwnedRecordingId();
    if (!recordingId || (owned && owned !== recordingId) || this.state.status === "starting" ||
      this.state.status === "finalizing") return;
    await this.refreshPausedRecording({
      recordingId,
      isCurrent: () => ticket === this.navigationTicket,
    });
  };

  /**
   * Withdraws the recovery dialog's offer, leaving the recording untouched and
   * its badge in place. Only a later navigation to it, or a Start, offers it
   * again, since passive checks keep an offer but never make one.
   */
  dismissRecoveryOffer = () => {
    this.offerPutAwayAt = this.captureActionTicket;
    this.setState({ pausedRecording: null, putAwayOfferId: this.state.pausedRecording?.id ?? null });
  };

  /**
   * Lets go of the capture a failed Stop left in this tab if it has ended
   * elsewhere since. Only the server can say, and asked to pause a paused
   * capture it changes nothing. A pause still owed finds out by itself.
   * Resolves with whether this very pause found that.
   */
  private releaseIfEndedElsewhere = async (): Promise<boolean> => {
    if (!this.runtime || this.state.status !== "paused" || this.unconfirmedPause) return false;
    this.unconfirmedPause = owePause(this.runtime.recordingId);
    return isEndedForThisTab(await this.sendServerPause({ drainFirst: false }));
  };

  /**
   * What a Start does first in a tab that still holds a capture, which only a
   * failed stop or discard leaves enabled: until the pause reaches the server
   * and the recording is offered, or once the user put that offer away. It
   * offers the recording again, or says why nothing starts.
   *
   * Resolves with whether the capture has ended elsewhere, so that Start can go
   * on. An action begun while the server was asked has taken Start's place.
   */
  private clearHeldCaptureForStart = async (held: RecordingId): Promise<boolean> => {
    let ticket = this.captureActionTicket;
    const ended = await this.releaseIfEndedElsewhere();
    // Letting go of the capture took a ticket itself.
    if (ended) ticket += 1;
    if (ticket !== this.captureActionTicket) return false;
    const offered = await this.refreshPausedRecording(ended ? { onDemand: true } : { recordingId: held })
      .catch(() => null);
    if (offered || ticket !== this.captureActionTicket) return false;
    if (!ended) {
      this.setState({
        error: "The last recording was not stopped or discarded. Stop or discard it from its page before starting a new one.",
      });
    }
    return ended;
  };

  /** Closes the source question, starting and resuming nothing. */
  dismissSourceChoice = () => {
    if (this.state.sourceChoice) this.setState({ sourceChoice: null });
  };

  /**
   * Remembers what this tab is capturing, for a Resume after a reload, with
   * the source it records from.
   */
  private rememberPausedCapture = (context: Omit<PausedCaptureContext, "mode">) => {
    const runtimeMode = this.runtime?.recordingId === context.recordingId
      ? this.runtime.sources?.mode : undefined;
    const stored = runtimeMode ? null : readPausedCaptureContext();
    const mode = runtimeMode ??
      (stored?.recordingId === context.recordingId ? stored.mode : undefined);
    writePausedCaptureContext(mode ? { ...context, mode } : context);
  };

  /**
   * The shared tab, window or screen's video track while this tab captures
   * `recordingId`, for taking a still of it (Captures, #653). Null for a
   * microphone-only capture, another recording, or once media is released.
   * A caller must never stop it: ending the track ends the share, and that
   * stops the recording.
   */
  displayVideoTrack = (recordingId: RecordingId): MediaStreamTrack | null => {
    const runtime = this.runtime;
    if (!runtime || runtime.recordingId !== recordingId || runtime.mediaReleased) {
      return null;
    }
    const track = runtime.sources.displayStream?.getVideoTracks?.()[0];
    return track && track.readyState === "live" ? track : null;
  };

  /**
   * The source this tab records `recordingId` from, or null when it is not
   * capturing it. Read beside `runtimeActive`, which changes with it.
   */
  captureMode = (recordingId: RecordingId): CaptureMode | null => {
    const runtime = this.runtime;
    return runtime && runtime.recordingId === recordingId && !runtime.mediaReleased
      ? runtime.sources.mode
      : null;
  };

  subscribe = (listener: StateListener) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };

  attachLifecycle = (routeSignature: string) => {
    this.lifecycle.attach(routeSignature);
  };

  updateRouteSignature = (routeSignature: string) => {
    this.lifecycle.updateRouteSignature(routeSignature);
  };

  destroy = async () => {
    this.captureActionTicket += 1;
    this.navigationTicket += 1;
    this.lifecycle.detach();
    this.stopCaptureRecheck();
    await this.disposeRuntime();
  };

  /**
   * Finds the capture the user must decide about before starting anything new.
   *
   * Discovery updates badges without opening a dialog. Navigation and explicit
   * actions can offer a capture unless another tab of this browser holds it.
   * A capture still marked as uploading counts once the server judges it
   * stalled: its tab closed without the pause arriving, because it was signed
   * out or offline at the time (issue #519). One this tab runs, or any tab of
   * this browser holds, is live however quiet it looks, since that tab may only
   * be waiting for a sign-in or a connection.
   */
  refreshPausedRecording = async (options: RecoveryRequest = {}) => {
    const explicit = Boolean(options.onDemand || options.recordingId);
    if (!explicit && (this.state.status === "starting" || this.state.status === "finalizing")) {
      return this.state.pausedRecording;
    }
    if (options.onDemand) await this.releaseIfEndedElsewhere();
    const ticket = this.captureActionTicket;
    const unfinished = await getUnfinishedCaptures();
    const captures = unfinished.filter(isLiveCaptureInProgress);
    const found = await findAttentionRecordings(
      captures, this.getOwnedRecordingId(), reclaimableCapture());
    if (ticket !== this.captureActionTicket || options.isCurrent?.() === false) {
      // An action began meanwhile and will look again itself when it ends.
      return this.state.pausedRecording;
    }
    if (explicit) this.offerPutAwayAt = null;
    const putAwayOfferId = this.offerPutAwayAt === ticket ? this.state.putAwayOfferId : null;
    const ownedPause = captures.find((recording) => recording.id === this.getOwnedRecordingId() &&
      recording.status === RecordingStatus.PAUSED);
    // Put away, it is shown by its badge alone.
    const putAway = ownedPause?.id === putAwayOfferId ? ownedPause : undefined;
    const attentionRecordings = putAway ? [...found, putAway] : found;
    // While this tab holds a capture it can stop no other, so it offers none.
    const request = options.onDemand && this.runtime
      ? { recordingId: this.runtime.recordingId } : options;
    // Read the current offer at completion, so a passive check that finishes
    // after an explicit one keeps what it offered.
    const decision = (putAway ? undefined : ownedPause) ??
      selectRecoveryOffer(found, this.state.pausedRecording?.id ?? null, request);
    void this.settleAudioKeptForFinishedCaptures(unfinished);
    // A check that finds what is already shown publishes nothing: the
    // recordings list asks after every poll, and a new state re-renders each
    // consumer, a badge on every row of a long list among them (#900).
    const unchanged =
      JSON.stringify(decision) === JSON.stringify(this.state.pausedRecording) &&
      JSON.stringify(attentionRecordings) === JSON.stringify(this.state.attentionRecordings) &&
      putAwayOfferId === this.state.putAwayOfferId &&
      this.state.ownedRecordingId === this.getOwnedRecordingId();
    if (!unchanged) this.setState({ pausedRecording: decision, putAwayOfferId, attentionRecordings });
    if (this.runtime || captures.length === 0) {
      this.stopCaptureRecheck();
    } else {
      this.startCaptureRecheck();
    }
    return decision;
  };

  private startCaptureRecheck() {
    if (this.captureRecheckTimerId) {
      return;
    }
    // A hidden tab skips the checks and looks once it shows again.
    this.captureRecheckTimerId = setInterval(() => {
      if (document.visibilityState !== "hidden") this.recheckCaptures();
    }, CAPTURE_RECHECK_INTERVAL_MS);
    document.addEventListener("visibilitychange", this.recheckCapturesOnShow);
  }

  private recheckCaptures() {
    // A start, resume or stop under way looks again itself when it ends.
    if (this.state.status === "starting" || this.state.status === "finalizing") {
      return;
    }
    void this.refreshPausedRecording().catch(() => {});
  }

  private recheckCapturesOnShow = () => {
    if (document.visibilityState !== "hidden") this.recheckCaptures();
  };

  private stopCaptureRecheck() {
    if (this.captureRecheckTimerId) {
      clearInterval(this.captureRecheckTimerId);
      this.captureRecheckTimerId = null;
      document.removeEventListener("visibilitychange", this.recheckCapturesOnShow);
    }
  }

  updateSettings = (patch: Partial<CaptureSettings>) => {
    const nextSettings = {
      ...this.state.settings,
      ...patch,
    };

    writeCaptureSettings(nextSettings);
    this.runtime?.mixer.applySettings({
      systemGain: nextSettings.systemGain,
      microphoneGain: nextSettings.microphoneGain,
    });
    this.setState({ settings: nextSettings });
  };

  clearError = () => {
    if (!this.state.error) {
      return;
    }

    this.setState({ error: null });
  };

  /** The audio context rate of this tab's capture of `recordingId`, if it has one. */
  private captureSampleRate = (recordingId: RecordingId) =>
    this.runtime?.recordingId === recordingId ? audioContextSampleRate(this.runtime.mixer) : null;

  private reportCaptureSourceAttempt = async (
    recordingId: RecordingId,
    payload: CaptureSourceReportPayload,
  ) => {
    logCaptureSourceReport(payload);
    try {
      await reportRecordingCaptureSources(recordingId, payload);
    } catch (error) {
      console.warn(
        "[capture] failed to send capture source report",
        recordingId,
        error,
      );
    }
  };

  /**
   * Starts a new recording. `mode` is the source the user picked in the
   * capture dialog; without it Recording source decides, and Ask each time
   * opens the chooser and starts nothing yet.
   */
  start = async (
    name?: string,
    options: { mode?: CaptureMode } = {},
  ): Promise<StartCaptureResponse> => {
    if (this.state.status === "starting" || this.state.status === "finalizing") return null;
    if (this.runtime) {
      // Another click while the first still asks the server adds nothing.
      const ticket = this.captureActionTicket;
      if (this.startsAsking.has(ticket)) return null;
      this.startsAsking.add(ticket);
      const goOn = await this.clearHeldCaptureForStart(this.runtime.recordingId);
      this.startsAsking.delete(ticket);
      return goOn ? this.start(name, options) : null;
    }
    this.captureActionTicket += 1;
    const support = detectCaptureSupport();
    this.setState({ support });
    if (!support.supported) {
      // Thrown inside the click, so the provider has reported and cleared a
      // state error before the caller's catch looks for it: the caller alone
      // reports this one.
      this.setState({ status: "error" });
      throw new Error(UNSUPPORTED_MESSAGE);
    }

    const mode = resolveCaptureMode(support, this.state.settings, options.mode);
    if (mode === "ask") {
      // No request yet: the chooser's own click opens the share picker, with
      // the user activation the picker needs.
      this.setState({ sourceChoice: { action: "start", reason: "ask" } });
      return null;
    }
    if (mode === "loopback_device" && !this.state.settings.loopbackDeviceId) {
      // Nothing to record the meeting from, so nothing is started.
      this.setState({ sourceChoice: { action: "start", reason: "device_unset" } });
      return null;
    }
    this.setState({ status: "starting", error: null, sourceChoice: null });

    let initResponse;
    try {
      initResponse = await initRecording(name);

    } catch (error: unknown) {
      if (isLegalAcceptanceRefusal(error)) {
        // Refused until the terms of use are accepted (#1004). The API client
        // has asked for the notice, which takes the page; nothing started,
        // so this is no failure to report.
        this.setState({ status: "idle", error: legalRefusalMessage("record") });
        return null;
      }
      const detail =
        error instanceof AxiosError ? error.response?.data?.detail : null;

      if (isActiveRecordingConflictDetail(detail)) {
        // Start asks the server first and looks for a recording to recover
        // only when refused, so the share picker follows a single request.
        await this.refreshPausedRecording({ onDemand: true }).catch(() => {});
        if (this.state.pausedRecording) {
          // The recovery dialog says what to do with it.
          this.setState({ status: "paused" });
          return null;
        }
        const inAnotherTab = await isCaptureHeldInThisBrowser(detail.recording_id);
        this.setState({
          status: "idle",
          error: inAnotherTab
            ? "A recording is open in another tab. Stop or discard it there before starting a new one."
            : detail.message,
        });
      } else {
        this.setState({ status: "error", error: formatCaptureError(error) });
      }
      throw error;
    }

    this.resetCoverageTracking();
    this.setState({
      recordingId: initResponse.id,
      lastSequence: -1,
      elapsedSeconds: 0,
      coverageWarning: null,
      stopStage: null,
    });

    let sources: PickedCaptureSources | null = null;
    try {
      sources = await pickCaptureSource({
        mode,
        microphoneDeviceId: this.state.settings.microphoneDeviceId,
        settings: this.state.settings,
      });

      await this.activateRuntime({
        recordingId: initResponse.id,
        epoch: initResponse.capture_epoch,
        startSequence: 0,
        sources,
        captureReport: sources.captureReport,
        elapsedSeconds: 0,
      });
      const captureReport = sources.captureReport;
      sources = null;
      this.setState({
        status: "recording",
        recordingId: initResponse.id,
        error: null,
      });
      await this.reportCaptureSourceAttempt(
        initResponse.id,
        buildCaptureSourceReportPayload(captureReport, {
          attempt_kind: "start",
          outcome: "success",
          audio_context_sample_rate: this.captureSampleRate(initResponse.id),
        }),
      );
      clearPausedCaptureContext();
      await this.refreshPausedRecording().catch(() => {});
      return {
        recordingId: initResponse.id,
        name: initResponse.name,
        resumed: false,
      };

    } catch (error: unknown) {
      if (error instanceof PickSourceError && error.captureReport) {
        await this.reportCaptureSourceAttempt(
          initResponse.id,
          buildCaptureSourceReportPayload(error.captureReport, {
            attempt_kind: "start",
            outcome: "failure",
            failure_code: error.code,
            failure_message: error.message,
          }),
        );
      }
      sources?.release();
      // A share cancelled, refused or without sound asks what to record
      // instead of reporting an error (issue #958).
      const choice = sourceChoiceAfter(error, this.state.settings);
      const audioNotStarted = error instanceof AudioNotStartedError;
      // Fenced with the init epoch: a picker left open long enough for the
      // reservation to stall may have seen another device take it over.
      await discardRecordingCapture(
        initResponse.id,
        choice
          ? SOURCE_CHOICE_DISCARD_REASONS[choice.reason]
          : audioNotStarted ? "audio_not_started" : undefined,
        { epoch: initResponse.capture_epoch },
      ).catch(() => {});

      if (choice) {
        this.setState({
          status: "idle",
          error: null,
          recordingId: null,
          lastSequence: -1,
          elapsedSeconds: 0,
          sourceChoice: { action: "start", ...choice },
        });
        await this.refreshPausedRecording().catch(() => {});
        return null;
      }

      const message = audioNotStarted ? AUDIO_NOT_STARTED_MESSAGE : formatCaptureError(error);
      this.setState({
        status: "error",
        error: message,
        recordingId: null,
        lastSequence: -1,
        elapsedSeconds: 0,
      });
      throw audioNotStarted ? new AudioNotStartedError(message, { cause: error }) : error;
    }
  };

  /**
   * Pauses the capture in this tab, then on the server.
   *
   * The tab reads paused as soon as its recorder stops taking audio, whatever
   * becomes of the request: a tab that reads recording while nothing is
   * recorded loses whatever the user says next (issue #582). The server is
   * told the way it is after an upload stall, once the queued audio has gone,
   * so a pause that does not reach it is sent again when the API next answers
   * and before any resume.
   *
   * Resolves once the server has the pause, or owes it with a warning when the
   * server could not be reached. Rejects when the server refused it, with the
   * tab still paused, or when the capture ended elsewhere.
   */
  pause = async () => {
    const runtime = this.runtime;
    const recordingId = this.state.recordingId;
    if (!runtime || !recordingId || this.state.status !== "recording") {
      return;
    }

    await runtime.recorder.pause();
    // An upload stall, a stop, an unload or a takeover may have acted while
    // the recorder paused, and owns the capture from here.
    if (this.runtime !== runtime || this.state.status !== "recording") {
      return;
    }
    releasePausedMicrophone(runtime, this.state.settings.releaseMicrophoneOnPause);
    this.stopElapsedTimer();
    this.rememberPausedCapture({
      recordingId,
      lastSequence: this.state.lastSequence,
      persistedAt: Date.now(),
    });
    this.setState({ status: "paused" });
    this.unconfirmedPause = owePause(recordingId);

    const error = await this.sendServerPause({ drainFirst: true });
    if (!error) {
      return;
    }
    if (isEndedForThisTab(error)) {
      throw await this.ifEndedElsewhere(error, runtime);
    }
    if (this.unconfirmedPause?.recordingId === recordingId) {
      useNotificationStore.getState().addNotification({
        type: "warning",
        message:
          "Recording paused. Nojoin could not reach the server to tell it, " +
          "and will once the connection returns.",
      });
      return;
    }
    throw new Error(formatCaptureError(error));
  };

  /**
   * Resumes a paused recording. A live pause keeps its tracks. Otherwise the
   * capture opens its sources again: from `mode`, the source the user picked
   * in the capture dialog, else the one the meeting recorded from, else
   * Recording source. Resolves to null when nothing resumed because the user
   * is being asked which source to record from (issue #958).
   */
  resume = async (
    recordingId?: RecordingId,
    options: { mode?: CaptureMode } = {},
  ): Promise<StartCaptureResult | null> => {
    const targetRecordingId =
      recordingId ?? this.state.pausedRecording?.id ?? this.state.recordingId;
    if (!targetRecordingId) {
      throw new Error("No paused recording is available to resume.");
    }
    if (this.pendingResume) {
      return this.pendingResume;
    }
    this.captureActionTicket += 1;
    const ticket = this.captureActionTicket;

    // Reusing the existing tracks is only valid while they are still live. After
    // a failed stop the runtime survives with its media released, and resuming
    // onto those dead tracks would record silence.
    if (
      this.runtime &&
      this.runtime.recordingId === targetRecordingId &&
      !this.runtime.mediaReleased &&
      this.state.status === "paused"
    ) {
      this.pendingResume = this.resumeRuntime(this.runtime, targetRecordingId, ticket, options.mode);
      return this.pendingResume;
    }

    const support = detectCaptureSupport();
    this.setState({ support });
    if (!support.supported) {
      // Thrown inside the click, so the provider has reported and cleared a
      // state error before the caller's catch looks for it: the caller alone
      // reports this one.
      this.setState({ status: "error" });
      throw new Error(UNSUPPORTED_MESSAGE);
    }

    // After a failed stop this tab still holds the capture, with its media
    // released. It resumes as the holder, so its own uploads, which may still
    // be sending, are not refused as a takeover's would be.
    const heldRuntime = this.runtime?.recordingId === targetRecordingId ? this.runtime : null;
    const remembered = readPausedCaptureContext();
    const mode = resolveCaptureMode(
      support,
      this.state.settings,
      options.mode,
      heldRuntime?.sources?.mode,
      remembered?.recordingId === targetRecordingId ? remembered.mode : undefined,
    );
    if (mode === "ask" || (mode === "loopback_device" && !this.state.settings.loopbackDeviceId)) {
      this.setState({
        sourceChoice: {
          action: "resume",
          reason: mode === "ask" ? "ask" : "device_unset",
          recordingId: targetRecordingId,
        },
      });
      return null;
    }

    // A share that is cancelled, refused or silent puts these back.
    const before = { status: this.state.status, recordingId: this.state.recordingId };
    this.setState({
      status: "starting",
      recordingId: targetRecordingId,
      error: null,
      sourceChoice: null,
    });

    let sources: PickedCaptureSources | null = null;
    let resumeResponse: Awaited<ReturnType<typeof resumeRecordingCapture>> | null = null;

    try {
      sources = await pickCaptureSource({
        mode,
        microphoneDeviceId: this.state.settings.microphoneDeviceId,
        settings: this.state.settings,
      });

      const reloaded = heldRuntime ? null : readPausedCaptureContext();
      const reclaimEpoch = reloaded?.recordingId === targetRecordingId ? reloaded.epoch : undefined;
      resumeResponse = await this.forCapture(
        targetRecordingId,
        heldRuntime ? heldRuntime.ownerId : signedInAccountId(),
        () => resumeRecordingCapture(targetRecordingId, { epoch: heldRuntime?.epoch, reclaimEpoch }),
      );
      // Audio a previous page recorded but never uploaded goes first, and new
      // audio continues numbering after it.
      const restoredSegments = await this.loadQueuedSegments(
        targetRecordingId,
        resumeResponse.last_sequence,
        continuingEpoch(resumeResponse, heldRuntime?.epoch),
      );
      for (const segment of restoredSegments) {
        this.noteSegmentLength(targetRecordingId, segment.sequence, segment.durationSeconds);
      }
      const lastRecordedSequence =
        restoredSegments.at(-1)?.sequence ?? resumeResponse.last_sequence;
      const startSequence = lastRecordedSequence + 1;
      await this.activateRuntime({
        recordingId: targetRecordingId,
        epoch: resumeResponse.capture_epoch,
        startSequence,
        uploadFromSequence: resumeResponse.last_sequence + 1,
        // The resume put its line break where the restored audio starts. The
        // first new segment moves it to where recording resumed (issue #815).
        resumeMark: restoredSegments.length
          ? { sequence: startSequence, mark: resumeResponse.last_sequence + 1 }
          : undefined,
        restoredSegments,
        sources,
        captureReport: sources.captureReport,
        elapsedSeconds: this.recordedSeconds(targetRecordingId, lastRecordedSequence),
      });
      const captureReport = sources.captureReport;
      sources = null;
      clearPausedCaptureContext();
      this.setState({
        status: "recording",
        recordingId: targetRecordingId,
        lastSequence: resumeResponse.last_sequence,
        error: null,
      });
      await this.reportCaptureSourceAttempt(
        targetRecordingId,
        buildCaptureSourceReportPayload(captureReport, {
          attempt_kind: "resume",
          outcome: "success",
          audio_context_sample_rate: this.captureSampleRate(targetRecordingId),
          source_changes: SOURCES_PICKED_AFRESH,
        }),
      );
      await this.refreshPausedRecording().catch(() => {});
      return { recordingId: targetRecordingId, resumed: true };

    } catch (error: unknown) {
      if (error instanceof PickSourceError && error.captureReport) {
        await this.reportCaptureSourceAttempt(
          targetRecordingId,
          buildCaptureSourceReportPayload(error.captureReport, {
            attempt_kind: "resume",
            outcome: "failure",
            failure_code: error.code,
            failure_message: error.message,
          }),
        );
      }
      sources?.release();
      // The share comes before the server is told anything, so a share that
      // did not happen leaves the recording paused as it was, and asks what
      // to record instead of reporting an error (issue #958).
      const choice = resumeResponse ? null : sourceChoiceAfter(error, this.state.settings);
      if (choice) {
        this.setState({
          ...before,
          sourceChoice: { action: "resume", recordingId: targetRecordingId, ...choice },
        });
        await this.refreshPausedRecording().catch(() => {});
        return null;
      }
      if (isEndedForThisTab(error)) {
        throw await this.ifEndedElsewhere(error, heldRuntime);
      }
      if (resumeResponse) {
        const epoch = resumeResponse.capture_epoch;
        await pauseRecordingCapture(targetRecordingId, { epoch }).catch(() => {});
      }
      const audioNotStarted = error instanceof AudioNotStartedError;
      const message = audioNotStarted ? AUDIO_NOT_STARTED_ON_RESUME_MESSAGE : formatCaptureError(error);
      this.setState({ status: "error" });
      // A stalled capture whose own tab came back is refused, and is no longer
      // the user's to decide about here.
      await this.refreshPausedRecording().catch(() => {});
      // The error goes in last, straight before the rejection, as Start's does.
      // The page shows and clears the state's error once it renders, which the
      // refresh gives it time to do, and the caller reports the thrown error
      // itself only while the state holds none: set before the refresh, it was
      // shown twice (issue #926).
      this.setState({ error: message });
      throw audioNotStarted ? new AudioNotStartedError(message, { cause: error }) : error;
    }
  };

  private resumeRuntime = async (
    runtime: ActiveRuntime,
    recordingId: RecordingId,
    ticket: number,
    mode?: CaptureMode,
  ): Promise<StartCaptureResult | null> => {
    const released = Boolean(runtime.microphoneReleased);
    const isCurrent = () => this.runtime === runtime && !runtime.mediaReleased &&
      this.state.status === "paused" && ticket === this.captureActionTicket;
    // What the capture recorded from before the pause, for the source report.
    const reportBefore = runtime.captureReport;
    const reopened: ReopenedCaptureSource[] = released ? ["microphone"] : [];
    let usedDefault = false;
    let response;
    try {
      await this.confirmUnconfirmedPause();
      if (released) {
        usedDefault = await reconnectPausedMicrophone(runtime, this.state.settings, isCurrent);
      }
      // An audio device whose input ended during the pause, or ended it, is
      // opened again from Settings, with no fallback (issue #793). Resume
      // microphone only, chosen when it was not there, goes on without it:
      // channel 0 stays silent, as in any microphone-only recording.
      if (loopbackDeviceEnded(runtime.sources)) {
        if (mode === "microphone_only") {
          this.continueWithoutLoopbackDevice(runtime);
        } else {
          await reconnectLoopbackDevice(runtime, this.state.settings, isCurrent);
          reopened.push("audio_device");
          this.watchLoopbackDevice(runtime);
        }
      }
      // A context the browser suspended or interrupted during the pause would
      // record nothing, so the server is told only once it renders again.
      if (!(await runtime.mixer.resumeContext(AUDIO_CONTEXT_RESUME_TIMEOUT_MS))) {
        throw new Error(AUDIO_CONTEXT_NOT_RUNNING_MESSAGE);
      }
      assertMicrophoneResumeCurrent(isCurrent);
      // Keep this tab's epoch: resuming elsewhere must still refuse this holder.
      // The queue from before the pause uploads after this, so the server is
      // told where the new audio starts (issue #815).
      const nextSequence = runtime.recorder.nextSegmentSequence;
      response = await retryAfterSignIn(() =>
        this.forCapture(recordingId, runtime.ownerId, () =>
          resumeRecordingCapture(recordingId, { epoch: runtime.epoch, nextSequence }),
        ),
      );
      // A stalled uploader retries its retained queue before new audio.
      runtime.uploader.recover();
      await runtime.recorder.resume();
      // A Stop or Discard while the server or recorder resumed owns it now.
      assertMicrophoneResumeCurrent(isCurrent);
    } catch (error: unknown) {
      // Whatever overtook this Resume owns the capture and reports its own
      // outcome, so even a server refusal is left to it.
      if (!isCurrent()) {
        throw error instanceof CaptureResumeSupersededError
          ? error : new CaptureResumeSupersededError({ cause: error });
      }
      if (released) releasePausedMicrophone(runtime, true);
      // An audio device that is not there, or no longer chosen, asks what to
      // record, as at Start, with the recording left paused.
      if (
        error instanceof LoopbackDeviceError &&
        (error.failure === "unavailable" || error.failure === "unset")
      ) {
        this.setState({
          status: "paused",
          error: null,
          sourceChoice: {
            action: "resume",
            reason: error.failure === "unset" ? "device_unset" : "device_unavailable",
            recordingId,
          },
        });
        return null;
      }
      // A capture that ended elsewhere reports its own message below.
      if (!isEndedForThisTab(error)) {
        this.setState({ status: "paused", error: formatCaptureError(error) });
      }
      throw await this.ifEndedElsewhere(error, runtime);
    } finally {
      this.pendingResume = null;
    }
    this.startElapsedTimer(this.state.elapsedSeconds);
    clearPausedCaptureContext();
    this.setState({
      status: "recording",
      recordingId,
      lastSequence: Math.max(response.last_sequence, this.state.lastSequence),
      error: null,
    });
    this.warnMicrophoneFallback(usedDefault);
    await this.reportCaptureSourceAttempt(
      recordingId,
      buildCaptureSourceReportPayload(
        {
          ...runtime.captureReport,
          // Gains change while recording; these are the ones it resumes with.
          configured_microphone_gain: this.state.settings.microphoneGain,
          configured_system_gain: this.state.settings.systemGain,
        },
        {
          attempt_kind: "resume",
          outcome: "success",
          notes: released ? [] : ["reused_existing_browser_tracks"],
          audio_context_sample_rate: audioContextSampleRate(runtime.mixer),
          source_changes: describeReopenedSources(reportBefore, runtime.captureReport, reopened),
        },
      ),
    );
    await this.refreshPausedRecording().catch(() => {});
    return { recordingId, resumed: true };
  };

  private warnMicrophoneFallback = (usedDefault: boolean) => {
    if (usedDefault) {
      useNotificationStore.getState().addNotification({
        type: "warning",
        message: "The selected microphone is not available, so Nojoin is recording from the system default microphone.",
      });
    }
  };

  /**
   * Stops capture and queues final processing.
   *
   * Valid whether or not a browser runtime is still attached: a recording whose
   * runtime was torn down (tab reload, guarded exit) is finalized from its
   * uploaded segments alone. The server accepts finalize for a PAUSED recording,
   * so no resume round trip is needed first, which also removes the ordering
   * race that could skip the resume and strand the recording (issue #166).
   *
   * Every pre-finalize stage is bounded. A stage that times out is logged and
   * skipped rather than awaited forever: the server decides whether the segments
   * are complete, and a retryable 409 beats an infinite hang with no finalize.
   */
  stop = async (recordingId?: RecordingId): Promise<Recording> => {
    // An explicit id matters when the runtime is gone and this tab never held
    // the capture: the paused recording is then known only from the server.
    const targetRecordingId =
      recordingId ?? this.state.recordingId ?? this.state.pausedRecording?.id;
    if (!targetRecordingId) {
      throw new Error("No active recording is available to finalize.");
    }
    this.assertCaptureControlAllowed(targetRecordingId);
    this.captureActionTicket += 1;

    const hadRuntime = Boolean(this.runtime);
    const runtime = this.runtime;
    const offerEpoch = runtime ? undefined : this.offeredEpoch(targetRecordingId);
    // Finalize accepts an uploading recording, and a stop that fails owes the
    // pause again.
    this.forgetUnconfirmedPause();
    this.setState({ status: "finalizing", error: null, finalizeRetry: null });

    try {
      if (runtime) {
        this.setStopStage("stopping-recorder");
        await withStageTimeout(
          "stopping-recorder",
          runtime.recorder.stop({ emitTail: true }),
          RECORDER_STOP_TIMEOUT_MS,
        );

        this.setStopStage("releasing-media");
        // Once the recorder has stopped, every recorded segment is in the
        // uploader's queue, so the microphone and shared tab are no longer
        // needed. Release them before the upload rather than after it: a long
        // queue takes minutes to send, and a signed-out tab waits for the user
        // to sign back in first (issue #502), and the browser's recording
        // indicator should not stay lit through either. Stopping the elapsed
        // timer here also keeps that wait out of the elapsed time sent with
        // finalize.
        await this.releaseRuntimeMedia();

        this.setStopStage("flushing-uploads");
        runtime.uploader.recover();
        try {
          await runtime.uploader.waitForIdle({
            timeoutMs: UPLOAD_FLUSH_TIMEOUT_MS,
          });
        } catch (flushError: unknown) {
          // Nothing of this tab's can finish a capture carried on or stopped
          // elsewhere.
          if (isEndedForThisTab(flushError)) {
            throw flushError;
          }
          // Keep going: finalize refuses an incomplete upload with a retryable
          // 409, which is a far better outcome than never calling it.
          console.warn(
            "[capture] stop stage \"flushing-uploads\" did not drain cleanly",
            flushError,
          );
        }
      } else {
        await this.uploadStoredSegments(targetRecordingId, offerEpoch);
      }

      this.setStopStage("finalizing");
      const ownCapture = runtime?.recordingId === targetRecordingId ? runtime : null;
      const recording = await this.finalizeRecordingWhenReady(
        targetRecordingId,
        hadRuntime ? this.state.elapsedSeconds : undefined,
        ownCapture ? ownCapture.epoch : offerEpoch,
        ownCapture ? ownCapture.ownerId : signedInAccountId(),
      );
      clearPausedCaptureContext();
      await this.segmentStore.clear(targetRecordingId).catch(() => {});
      await this.disposeRuntime();
      this.reportCoverageOnStop(recording);
      this.reportDamagedAudio(recording);
      this.setState({
        status: "idle",
        error: null,
        lastSequence: -1,
        elapsedSeconds: 0,
        recordingId: null,
        pausedRecording: null,
        runtimeActive: false,
        levels: DEFAULT_CAPTURE_LEVELS,
        finalizeRetry: null,
        stopStage: null,
      });
      await this.refreshPausedRecording().catch(() => {});
      this.lifecycle.updateRecordingId(null);
      return recording;

    } catch (error: unknown) {
      if (isEndedForThisTab(error)) {
        throw await this.ifEndedElsewhere(error, runtime);
      }
      const message = formatCaptureError(error);
      console.error(
        `[capture] stop failed during stage "${this.state.stopStage}"`,
        error,
      );
      // Never leave the controller in "finalizing": every transport control is
      // disabled in that state, leaving the UI with no way back. Settling on
      // "paused" matches the server and keeps stop retryable.
      await this.settleAfterFailedStop(targetRecordingId, hadRuntime, message);
      throw new Error(message);
    }
  };

  /**
   * Returns the controller to a state the user can act from after a failed stop.
   *
   * The media tracks are released either way: the recorded audio is already
   * server-side, and holding the microphone open through a failure just leaves
   * the browser recording indicator lit with no way to clear it.
   *
   * A stop never pauses on the server, so after a failed one the server can
   * still hold this tab's capture as uploading. It is told the capture is
   * paused, as after an upload stall, so the recording is offered for resume,
   * stop or discard rather than read as still in progress.
   *
   * `message` goes into the state last, so the caller rejects straight after
   * this returns.
   */
  private settleAfterFailedStop = async (
    recordingId: RecordingId,
    hadRuntime: boolean,
    message: string,
  ) => {
    try {
      await this.releaseRuntimeMedia();
    } catch (releaseError: unknown) {
      console.warn("[capture] failed to release media after a failed stop", releaseError);
    }

    if (hadRuntime) {
      this.rememberPausedCapture({
        recordingId,
        lastSequence: this.state.lastSequence,
        persistedAt: Date.now(),
      });
      this.unconfirmedPause = owePause(recordingId);
    }

    // The runtime object is kept even though its media is gone, so a retried
    // stop can still flush whatever the uploader is holding. runtimeActive goes
    // false so the transport controls disable and resume re-acquires sources.
    this.setState({
      status: "paused",
      recordingId,
      finalizeRetry: null,
      stopStage: null,
      runtimeActive: false,
      levels: DEFAULT_CAPTURE_LEVELS,
    });
    void this.sendServerPause({ drainFirst: false });
    await this.refreshPausedRecording().catch(() => {});
    // The error goes in last, straight before the rejection, as Resume's does.
    // The page shows and clears the state's error once it renders, which the
    // refresh gives it time to do, and the caller reports the thrown error
    // itself only while the state holds none: set before the refresh, a failed
    // Stop or Discard was shown twice (issue #930).
    this.setState({ error: message });
  };

  private setStopStage = (stage: CaptureStopStage) => {
    console.info(`[capture] stop stage: ${stage}`);
    this.setState({ stopStage: stage });
  };

  /**
   * `fenceEpoch`, the epoch this tab held before a reload, has the server
   * refuse the discard once the capture has been taken over elsewhere. With no
   * capture of its own and no fence, the tab sends its offer's epoch instead.
   */
  cancel = async (recordingId?: RecordingId, fenceEpoch?: number) => {
    const targetRecordingId =
      recordingId ?? this.state.pausedRecording?.id ?? this.state.recordingId;
    if (!targetRecordingId) {
      return;
    }
    this.assertCaptureControlAllowed(targetRecordingId);
    this.captureActionTicket += 1;

    // A tab whose capture continued elsewhere must not delete it from under
    // the tab now running it, nor delete one stopped elsewhere and now being
    // processed. A discard of an offer is fenced by the offer's epoch.
    const ownCapture = this.runtime?.recordingId === targetRecordingId ? this.runtime : null;
    const epoch = ownCapture ? ownCapture.epoch : fenceEpoch ?? this.offeredEpoch(targetRecordingId);
    const ownerId = ownCapture ? ownCapture.ownerId : signedInAccountId();
    try {
      if (ownCapture) {
        this.setState({ status: "finalizing", error: null, stopStage: null });
        await ownCapture.recorder.stop({ emitTail: false }).catch(() => {});
        await this.releaseRuntimeMedia();
      }
      await this.forCapture(targetRecordingId, ownerId, () =>
        discardRecordingCapture(targetRecordingId, undefined, { epoch }),
      );
    } catch (error: unknown) {
      // Discarded elsewhere already, which is what was asked for.
      if (!(error instanceof CaptureDiscardedError)) {
        if (isEndedForThisTab(error)) throw await this.ifEndedElsewhere(error, ownCapture);
        if (ownCapture) await this.settleAfterFailedStop(targetRecordingId, true, formatCaptureError(error));
        throw error;
      }
    }
    await this.disposeRuntime();
    // A check that began while the discard was in flight may still list it.
    this.captureActionTicket += 1;
    await this.segmentStore.clear(targetRecordingId).catch(() => {});
    clearPausedCaptureContext();
    this.resetCoverageTracking();
    this.setState({
      status: "idle",
      error: null,
      lastSequence: -1,
      elapsedSeconds: 0,
      recordingId: null,
      pausedRecording: null,
      runtimeActive: false,
      levels: DEFAULT_CAPTURE_LEVELS,
      coverageWarning: null,
      stopStage: null,
    });
    this.lifecycle.updateRecordingId(null);
    dispatchRecordingRemoved(targetRecordingId);
    await this.refreshPausedRecording().catch(() => {});
  };

  /** Stored conflict IDs are not ownership; remote controls require a current offer. */
  private assertCaptureControlAllowed = (recordingId: RecordingId) => {
    if (this.runtime) {
      if (this.runtime.recordingId === recordingId) return;
      throw new Error("Use the controls for the recording captured in this tab.");
    }
    // Discovery already left out captures another tab of this browser holds.
    const offered = this.state.pausedRecording?.id === recordingId ||
      this.state.attentionRecordings.some((recording) => recording.id === recordingId);
    if (!offered) {
      throw new Error("Open the recording to recover it, or use the tab that is capturing it.");
    }
  };

  /**
   * The capture epoch of the recovery offer for `recordingId`, sent with a stop
   * or discard this tab makes with no capture of its own (the resume-or-discard
   * dialog, the reloaded recording's header, the list). The server refuses it
   * once another tab or device has taken the capture over since, as it refuses
   * that offer's Resume (issue #789).
   */
  private offeredEpoch = (recordingId: RecordingId): number | undefined =>
    (this.state.pausedRecording?.id === recordingId
      ? this.state.pausedRecording
      : this.state.attentionRecordings.find((recording) => recording.id === recordingId)
    )?.capture_epoch;

  /**
   * Discards a paused recording this tab lost before it banked any audio.
   *
   * A document unload during capture is guarded: `handleGuardedExit` pauses the
   * recording so the audio already uploaded survives. That is right in the
   * middle of a meeting and wrong immediately after one starts. A `router.push`
   * degrades to a full-document navigation whenever Next.js finds the tab
   * running a different build from the server (any upgrade under an open tab
   * does it), and the app performs exactly such a push a second after `start()`
   * resolves. The guard then pauses a recording that is seconds old, and the
   * reloaded page opens the resume-or-discard modal over a meeting the user has
   * only just started.
   *
   * The guard itself has to stay: `beforeunload`/`pagehide` fire only for a real
   * unload, so skipping the pause would strand the recording in `UPLOADING`
   * with no client, where `POST /init` rejects every later start with
   * `active_recording_exists` and no modal offers a way out.
   *
   * So the pause stands and the prompt goes. `lastSequence` in the persisted
   * context is the uploader's own count of segments the server acknowledged;
   * below zero means nothing was banked and there is nothing for the user to
   * decide about. The context is per-tab `sessionStorage`, so this only ever
   * acts on a capture this tab owned and lost. A recording paused any other way
   * still goes to the modal.
   */
  discardEmptyInterruptedRecording = async (): Promise<boolean> => {
    const context = readPausedCaptureContext();
    const paused = this.state.pausedRecording ?? this.state.attentionRecordings.find(
      (recording) => recording.id === context?.recordingId,
    );
    if (!paused || this.runtime) {
      return false;
    }

    if (
      !context ||
      context.recordingId !== paused.id ||
      context.lastSequence >= 0
    ) {
      return false;
    }

    // Audio recorded but never uploaded is still audio worth the user's decision.
    const queued = await this.segmentStore.list(paused.id).catch(() => []);
    if (queued.length > 0) {
      return false;
    }

    // Fenced with the epoch this tab held: a capture taken over elsewhere since
    // belongs to that tab or device, and the server refuses to delete it.
    await this.cancel(paused.id, context.epoch);
    useNotificationStore.getState().addNotification({
      type: "warning",
      message:
        "The last recording was interrupted before any audio was captured, " +
        "so it was discarded. Start the meeting again to record.",
    });
    return true;
  };

  /**
   * The stored segments that continue what the server holds.
   *
   * Anything the server already has is removed from the store, since it was
   * uploaded. So is everything else that cannot be sent: audio past a gap,
   * which could never be finalized, and audio kept under an epoch other than
   * `epoch`, which was recorded before the capture was carried on elsewhere
   * and would land out of order or over the audio recorded since (issue
   * #570). That audio is kept to download instead (issue #605).
   */
  private loadQueuedSegments = (
    recordingId: RecordingId,
    serverLastSequence: number,
    epoch: number,
  ): Promise<StoredSegment[]> =>
    this.keptAudioTask(recordingId, async () => {
      const stored = await this.segmentStore.list(recordingId).catch((error: unknown) => {
        console.warn("[capture] could not read queued segments from the browser", error);
        return [] as StoredSegment[];
      });
      const ofThisCapture = (segment: StoredSegment) => storedSegmentEpoch(segment) === epoch;
      const usable = contiguousSegmentsAfter(stored.filter(ofThisCapture), serverLastSequence);
      const usableSequences = new Set(usable.map((segment) => segment.sequence));
      const leftOut: StoredSegment[] = [];
      for (const segment of stored) {
        if (usableSequences.has(segment.sequence)) {
          continue;
        }
        if (ofThisCapture(segment) && segment.sequence <= serverLastSequence) {
          void this.segmentStore.remove(recordingId, segment.sequence).catch(() => {});
        } else {
          leftOut.push(segment);
        }
      }
      const paused = this.state.pausedRecording;
      const kept = await this.keepLeftOutAudio(recordingId, leftOut, {
        recordingName: paused?.id === recordingId ? paused.name : undefined,
      });
      if (kept === 0) {
        this.reportLeftOutAudio(leftOut.filter((segment) => !ofThisCapture(segment)));
      }
      return usable;
    });

  /**
   * Runs `task` once any earlier one for the same recording's kept audio has
   * finished, so audio is set aside once and a resume reads the store only
   * after it has been. A check for finished captures passes over a recording
   * with a task under way.
   */
  private keptAudioTask = <T>(recordingId: RecordingId, task: () => Promise<T>): Promise<T> => {
    const previous = this.settingAside.get(recordingId) ?? Promise.resolve();
    const run = previous.catch(() => {}).then(task);
    this.settingAside.set(recordingId, run);
    const release = () => {
      if (this.settingAside.get(recordingId) === run) {
        this.settingAside.delete(recordingId);
      }
    };
    run.then(release, release);
    return run;
  };

  /**
   * Moves kept audio that can never join its recording out of the capture
   * store, keeping it as one FLAC file for its owner to download (issue #605).
   *
   * The segments leave the store whatever happens, as they did before there
   * was anything to download: left there, they would be sent with a later
   * capture of the recording or collide with audio it records. Returns the
   * seconds kept, 0 when none could be: the segments could not be read or
   * joined, the browser refused the write, or no account is known to own them.
   */
  private keepLeftOutAudio = async (
    recordingId: RecordingId,
    segments: StoredSegment[],
    details: { ownerId?: number; recordingName?: string },
  ): Promise<number> => {
    if (segments.length === 0) {
      return 0;
    }
    let kept = 0;
    try {
      const ownerId =
        details.ownerId ??
        segments.find((segment) => segment.ownerId !== undefined)?.ownerId ??
        signedInAccountId();
      const joined =
        ownerId === undefined
          ? null
          : joinFlacSegments(
              await Promise.all(
                segments.map(async (segment) => new Uint8Array(await segment.blob.arrayBuffer())),
              ),
            );
      if (ownerId !== undefined && joined) {
        const keptAt = Date.now();
        const seconds = joined.frames / joined.sampleRate;
        await this.leftOutAudio.put({
          id: `${recordingId}-${segments[0].sequence}-${keptAt}`,
          recordingId,
          ...(details.recordingName ? { recordingName: details.recordingName } : {}),
          ownerId,
          blob: new Blob([joined.bytes], { type: FLAC_MIME_TYPE }),
          seconds,
          keptAt,
        });
        kept = seconds;
      }
    } catch (error: unknown) {
      console.warn("[capture] could not keep audio left out of a recording to download", error);
    }
    await Promise.all(
      segments.map((segment) =>
        this.segmentStore.remove(recordingId, segment.sequence).catch(() => {}),
      ),
    );
    if (kept > 0) {
      console.info("[capture] kept audio left out of a recording to download", {
        recordingId,
        seconds: kept,
      });
      void this.offerLeftOutAudio();
    }
    return kept;
  };

  /** Offers the signed-in account the audio left out of its recordings. */
  private offerLeftOutAudio = async () => {
    try {
      await offerLeftOutAudio({
        store: this.leftOutAudio,
        closed: this.closedLeftOutOffers,
        signedInAs: async () =>
          signedInAccountId() ?? (await getUserMe().catch(() => null))?.id,
      });
    } catch (error: unknown) {
      console.warn("[capture] could not offer audio left out of a recording", error);
    }
  };

  /**
   * Keeps to download the audio a tab had not uploaded when its capture
   * continued or was stopped elsewhere (issue #605). Audio of a recording
   * discarded elsewhere is not offered: the check for finished captures
   * removes it, as the discard asked.
   */
  private setAsideStoodDownAudio = (runtime: ActiveRuntime | null, error: unknown) => {
    if (!runtime || error instanceof CaptureDiscardedError) {
      return Promise.resolve(0);
    }
    const { recordingId, epoch, ownerId, uploader } = runtime;
    return this.keptAudioTask(recordingId, async () => {
      await uploader.settled();
      const stored = await this.segmentStore.list(recordingId);
      const leftOut = stored.filter((segment) => storedSegmentEpoch(segment) === epoch);
      if (leftOut.length === 0) {
        return 0;
      }
      const recordingName = await getRecording(recordingId).then(
        (recording) => recording?.name,
        () => undefined,
      );
      return this.keepLeftOutAudio(recordingId, leftOut, { ownerId, recordingName });
    });
  };

  /**
   * Settles the audio this browser kept for captures that have finished
   * elsewhere (issues #589, #605), then offers what was left out.
   *
   * Kept audio is sent only when this browser resumes or stops its capture, so
   * audio kept for one stopped, discarded or taken over and finished on another
   * device would otherwise stay for good, and none of it can join the
   * recording. A capture the server still lists as unfinished keeps its audio,
   * whoever holds it. Any other is looked up first. Audio of a recording the
   * server reports finished is kept to download. Audio of one it says does not
   * exist is removed, but only while this page is signed in as the account
   * that kept the audio: another account gets the same 404 for a recording it
   * does not own.
   */
  private settleAudioKeptForFinishedCaptures = async (unfinished: Recording[]) => {
    if (this.checkingKeptAudio) {
      return;
    }
    this.checkingKeptAudio = true;
    try {
      const listed = new Set(unfinished.map((recording) => recording.id));
      for (const recordingId of await this.segmentStore.recordingIds()) {
        if (
          listed.has(recordingId) ||
          this.runtime?.recordingId === recordingId ||
          this.keptAudioUndecided.has(recordingId) ||
          this.settingAside.has(recordingId)
        ) {
          continue;
        }
        const verdict = await this.judgeKeptAudio(recordingId);
        if (verdict === "undecided") {
          this.keptAudioUndecided.add(recordingId);
        } else if (verdict === "gone") {
          console.info("[capture] cleared audio kept for a recording discarded elsewhere", recordingId);
          await this.keptAudioTask(recordingId, () => this.segmentStore.clear(recordingId));
        } else if (verdict !== "unfinished") {
          await this.keptAudioTask(recordingId, async () =>
            this.keepLeftOutAudio(recordingId, await this.segmentStore.list(recordingId), {
              recordingName: verdict.name,
            }),
          );
        }
      }
    } catch (error: unknown) {
      console.warn("[capture] could not check the audio this browser kept", error);
    } finally {
      this.checkingKeptAudio = false;
    }
    await this.offerLeftOutAudio();
  };

  /**
   * What became of the recording audio was kept for: the recording, once it
   * is finished; "gone" once the server says it does not exist while this page
   * is signed in as the account the audio was kept under; "undecided" when a
   * 404 cannot say; and "unfinished" while it may still take the audio or the
   * server could not be asked.
   */
  private judgeKeptAudio = async (
    recordingId: RecordingId,
  ): Promise<Recording | "unfinished" | "gone" | "undecided"> => {
    try {
      const recording = await getRecording(recordingId);
      return isFinishedCapture(recording) ? recording : "unfinished";
    } catch (error: unknown) {
      if (!(error instanceof AxiosError) || error.response?.status !== 404) {
        return "unfinished";
      }
      const [kept] = await this.segmentStore.list(recordingId);
      if (kept?.ownerId === undefined) {
        return "undecided";
      }
      // Asked rather than read from the session, which a page that has only
      // just loaded may not have filled in yet.
      const signedInAs = await getUserMe().catch(() => null);
      if (!signedInAs) {
        return "unfinished";
      }
      return signedInAs.id === kept.ownerId ? "gone" : "undecided";
    }
  };

  /** Says how much audio was left out when none of it could be kept to download. */
  private reportLeftOutAudio(leftOut: StoredSegment[]) {
    if (leftOut.length === 0) {
      return;
    }
    const seconds = leftOut.reduce((total, segment) => total + segment.durationSeconds, 0);
    console.warn("[capture] left out audio kept from before the capture continued elsewhere", {
      segments: leftOut.length,
      seconds,
    });
    useNotificationStore.getState().addNotification({
      type: "warning",
      message:
        `About ${describeAudioLength(seconds)} of audio this browser kept for ` +
        "this recording was left out, because the recording continued in " +
        "another tab or on another device after it was recorded.",
    });
  }

  /**
   * Uploads what a previous page recorded but never sent, before a stop.
   *
   * This is the stop for a recording paused by a closed or reloaded tab: there
   * is no live uploader, only what the store kept.
   */
  private uploadStoredSegments = async (recordingId: RecordingId, offerEpoch: number | undefined) => {
    const stored = await this.segmentStore.list(recordingId).catch(() => []);
    if (stored.length === 0) {
      return;
    }
    this.setStopStage("flushing-uploads");
    // Pausing an already paused recording changes nothing and reports the last
    // sequence the server holds, and its epoch. Only audio a tab of this
    // browser kept under that epoch continues the capture, and it is sent
    // under it, as that tab would have. The offer's epoch fences the pause, so
    // a capture taken over since is not paused under the tab now running it.
    const ownerId = signedInAccountId();
    const response = await retryAfterSignIn(() =>
      this.forCapture(recordingId, ownerId, () =>
        pauseRecordingCapture(recordingId, { epoch: offerEpoch })),
    );
    const segments = await this.loadQueuedSegments(
      recordingId,
      response.last_sequence,
      response.capture_epoch,
    );
    if (segments.length === 0) {
      return;
    }
    const uploader = createSegmentUploader({
      recordingId,
      epoch: response.capture_epoch,
      ownerId,
      initialSequence: response.last_sequence + 1,
      store: this.segmentStore,
      checkCaptureGone: (error) => this.captureGoneError(recordingId, ownerId, error),
      onQueueChange: (uploadQueue) => {
        this.setState({ uploadQueue });
      },
    });
    uploader.restore(segments);
    try {
      await uploader.waitForIdle({ timeoutMs: UPLOAD_FLUSH_TIMEOUT_MS });
    } finally {
      uploader.dispose();
      this.setState({ uploadQueue: EMPTY_UPLOAD_QUEUE });
    }
  };

  private activateRuntime = async (options: {
    recordingId: RecordingId;
    epoch: number;
    /** First sequence the recorder numbers new audio with. */
    startSequence: number;
    /** First sequence the server is missing, when queued audio precedes new audio. */
    uploadFromSequence?: number;
    /** The first new segment and the line break it moves, after restored audio. */
    resumeMark?: { sequence: number; mark: number };
    restoredSegments?: StoredSegment[];
    sources: PickedCaptureSources;
    captureReport: CaptureSourceReportSnapshot;
    elapsedSeconds?: number;
  }) => {
    await this.disposeRuntime();

    const mixer = await createCaptureMixer({
      // Channel 0: the share's audio, or the audio device (issue #793).
      displayStream: options.sources.displayStream ?? options.sources.loopbackStream,
      microphoneStream: options.sources.microphoneStream,
      systemGain: this.state.settings.systemGain,
      microphoneGain: this.state.settings.microphoneGain,
    });

    const ownerId = signedInAccountId();
    const uploader = createSegmentUploader({
      recordingId: options.recordingId,
      epoch: options.epoch,
      ownerId,
      initialSequence: options.uploadFromSequence ?? options.startSequence,
      resumeMark: options.resumeMark,
      store: this.segmentStore,
      checkCaptureGone: (error) => this.captureGoneError(options.recordingId, ownerId, error),
      onQueueChange: (uploadQueue) => {
        this.setState({ uploadQueue });
      },
      onUploaded: (sequence) => {
        this.setState({
          lastSequence: sequence,
          elapsedSeconds: Math.max(
            this.state.elapsedSeconds,
            this.recordedSeconds(options.recordingId, sequence),
          ),
        });
        this.evaluateCoverage();
      },
      onStalled: async (error) => {
        await this.handleUploaderStalled(options.recordingId, error);
      },
      onCaptureEnded: async (error) => {
        const runtime = this.runtime;
        // A stop under way reports it itself, once its flush fails.
        if (runtime?.uploader === uploader && this.state.status !== "finalizing") {
          await this.captureEndedElsewhere(runtime, error);
        }
      },
    });

    const waveform = createWaveformMonitor({
      systemAnalyser: mixer.systemAnalyser,
      microphoneAnalyser: mixer.microphoneAnalyser,
      mixedAnalyser: mixer.mixedAnalyser,
      onBeforeLevels: mixer.updateAutomaticGain,
      onLevels: (levels) => {
        this.setState({ levels });
      },
    });

    if (options.restoredSegments?.length) {
      uploader.restore(options.restoredSegments);
    }

    const recorder = createBrowserRecorder({
      source: mixer.pcmSource,
      startSequence: options.startSequence,
      onChunk: ({ sequence, blob, durationSeconds }) => {
        this.noteSegmentLength(options.recordingId, sequence, durationSeconds);
        uploader.enqueue(sequence, blob, durationSeconds);
      },
      onError: (error) => {
        this.setState({ status: "error", error: error.message });
      },
      onStall: (info) => {
        this.handleRecorderStall(info);
      },
    });

    recorder.start();
    waveform.start();

    let displayTracksCleanup: (() => void) | undefined;
    if (options.sources.displayStream) {
      const displayStream = options.sources.displayStream;
      const tracks = [...displayStream.getAudioTracks(), ...displayStream.getVideoTracks()];
      let displaySharingEndedHandled = false;

      const handleEnded = () => {
        if (displaySharingEndedHandled) return;

        const currentRecordingId = this.state.recordingId;
        const status = this.state.status;
        if (
          currentRecordingId === options.recordingId &&
          (status === "recording" || status === "paused") &&
          this.runtime
        ) {
          displaySharingEndedHandled = true;
          useNotificationStore.getState().addNotification({
            type: "info",
            message: "Screen sharing ended. The recording has been stopped and saved.",
          });
          this.stop().catch((err) => {
            console.error("[capture] failed to stop recording after sharing ended", err);
          });
        }
      };

      for (const track of tracks) {
        track.addEventListener("ended", handleEnded);
      }

      displayTracksCleanup = () => {
        for (const track of tracks) {
          track.removeEventListener("ended", handleEnded);
        }
      };
    }

    const runtime: ActiveRuntime = {
      recordingId: options.recordingId,
      epoch: options.epoch,
      ownerId,
      sources: options.sources,
      captureReport: options.captureReport,
      mixer,
      recorder,
      uploader,
      waveform,
      displayTracksCleanup,
      releaseCaptureLock: holdCaptureLock(options.recordingId),
    };
    this.runtime = runtime;
    this.watchLoopbackDevice(runtime);
    this.stopCaptureRecheck();
    this.setState({ runtimeActive: true });
    this.startElapsedTimer(options.elapsedSeconds ?? this.state.elapsedSeconds);
    this.lifecycle.updateRecordingId(options.recordingId);
    this.lifecycle.resetGuard();
  };

  /**
   * Listens for the audio device's input ending, as it does when the device
   * is unplugged or the system takes it away. Unlike a share's end, which is
   * the user stopping it and stops the recording, that pauses the recording
   * with everything recorded kept, and Resume opens the device again
   * (issue #793). Called again for each stream a Resume opens.
   */
  private watchLoopbackDevice = (runtime: ActiveRuntime) => {
    runtime.loopbackTracksCleanup?.();
    runtime.loopbackTracksCleanup = undefined;
    const tracks = runtime.sources.loopbackStream?.getAudioTracks() ?? [];
    if (tracks.length === 0) return;
    const handleEnded = () => {
      void this.handleLoopbackDeviceEnded(runtime);
    };
    for (const track of tracks) {
      track.addEventListener("ended", handleEnded);
    }
    runtime.loopbackTracksCleanup = () => {
      for (const track of tracks) {
        track.removeEventListener("ended", handleEnded);
      }
    };
  };

  private continueWithoutLoopbackDevice = (runtime: ActiveRuntime) => {
    runtime.loopbackTracksCleanup?.();
    runtime.loopbackTracksCleanup = undefined;
    runtime.sources.mode = "microphone_only";
    runtime.captureReport = {
      ...runtime.captureReport,
      mode: "microphone_only",
      shared_audio_available: false,
      notes: [...runtime.captureReport.notes, "resumed_without_loopback_device"],
    };
  };

  private handleLoopbackDeviceEnded = async (runtime: ActiveRuntime) => {
    // A paused capture opens the device again when it resumes.
    if (this.runtime !== runtime || runtime.mediaReleased || this.state.status !== "recording") {
      return;
    }
    console.warn("[capture] the audio device's input ended; pausing the recording", runtime.recordingId);
    useNotificationStore.getState().addNotification({
      type: "warning",
      persistent: true,
      message: LOOPBACK_ENDED_MESSAGE,
    });
    try {
      // As the Pause control does: the tab reads paused at once and the
      // server is told, now or once it can be reached.
      await this.pause();
    } catch (error: unknown) {
      console.warn("[capture] pausing after the audio device ended failed", error);
    }
  };

  private handleUploaderStalled = async (
    recordingId: RecordingId,
    error: Error,
  ) => {
    const runtime = this.runtime;
    const ownCapture = Boolean(runtime) && this.state.recordingId === recordingId;
    if (ownCapture && this.state.status === "paused") {
      // The queue sent ahead of an owed pause stalled, and the pause goes next
      // anyway. After an earlier stall the user has already been told; a
      // pause from the controls warns if the server cannot be reached.
      return;
    }

    this.setState({ error: error.message || formatCaptureError(error) });

    if (!runtime || !ownCapture) {
      return;
    }

    if (this.state.status === "finalizing") {
      // stop() owns the stalled uploader here: it surfaces the failure and
      // leaves the recording resumable, so do not pause underneath it.
      return;
    }

    // The stalled uploader keeps its queued segments; pause capture so no
    // further audio is recorded until the user resumes and uploads retry.
    // This tab is paused from here on whether or not the server can be told,
    // and keeps the capture, its media and its queue (issue #568).
    await runtime.recorder.pause();
    // A stop may have begun while the recorder paused.
    if (this.runtime !== runtime || this.getState().status === "finalizing") {
      return;
    }
    releasePausedMicrophone(runtime, this.state.settings.releaseMicrophoneOnPause);
    this.stopElapsedTimer();
    this.rememberPausedCapture({
      recordingId,
      lastSequence: this.state.lastSequence,
      persistedAt: Date.now(),
    });
    this.setState({ status: "paused" });
    this.unconfirmedPause = owePause(recordingId);
    // Straight to the pause: the queue has only just failed to send. Not
    // awaited, so the uploader's failed send ends here whatever the request
    // does.
    void this.sendServerPause({ drainFirst: false });
  };

  /** Runs one attempt to send the unconfirmed pause, or joins the one under way. */
  private sendServerPause = (options: { drainFirst: boolean }): Promise<unknown> => {
    if (!this.serverPauseAttempt) {
      this.serverPauseAttempt = this.attemptServerPause(options.drainFirst).finally(() => {
        this.serverPauseAttempt = null;
        // A pause owed while this attempt served an earlier one, which a
        // failed stop can do, has not been sent yet.
        if (this.unconfirmedPause && !this.stopWatchingForServer) {
          void this.sendServerPause({ drainFirst: false });
        }
      });
    }
    return this.serverPauseAttempt;
  };

  /**
   * Tells the server about the pause this tab has already made.
   *
   * Resolves with the error when the server still has not received it, and with
   * null once it has or once no pause is owed. Never rejects.
   */
  private attemptServerPause = async (drainFirst: boolean): Promise<unknown> => {
    const pause = this.unconfirmedPause;
    const runtime = this.runtime;
    if (!pause) {
      return null;
    }
    if (!runtime || runtime.recordingId !== pause.recordingId) {
      this.forgetUnconfirmedPause();
      return null;
    }

    if (drainFirst) {
      // As with a pause from the controls, the audio this tab kept goes before
      // the pause, so a stop or resume from anywhere afterwards has all of it.
      runtime.uploader.recover();
      try {
        await runtime.uploader.waitForIdle();
      } catch {
        // Sending failed again. The pause below says whether the API answers.
      }
      if (this.unconfirmedPause !== pause) {
        return null;
      }
    }

    try {
      const response = await retryAfterSignIn(() =>
        this.forCapture(pause.recordingId, runtime.ownerId, () =>
          pauseRecordingCapture(pause.recordingId, { epoch: runtime.epoch }),
        ),
      );
      if (this.unconfirmedPause !== pause) {
        return null;
      }
      this.forgetUnconfirmedPause();
      const lastSequence = Math.max(response.last_sequence, this.state.lastSequence);
      this.rememberPausedCapture({
        recordingId: response.recording_id,
        lastSequence,
        persistedAt: Date.now(),
      });
      this.setState({
        lastSequence,
        elapsedSeconds: Math.max(
          this.state.elapsedSeconds,
          this.recordedSeconds(pause.recordingId, response.last_sequence),
        ),
      });
      await this.refreshPausedRecording().catch(() => {});
      return null;

    } catch (pauseError: unknown) {
      if (this.unconfirmedPause !== pause) {
        return null;
      }
      if (isEndedForThisTab(pauseError)) {
        this.forgetUnconfirmedPause();
        await this.captureEndedElsewhere(runtime, pauseError);
        return pauseError;
      }
      if (answeredByServer(pauseError)) {
        // A refusal is the server's answer, and asking again gets the same one.
        console.warn("[capture] the server refused the pause", pause.recordingId, pauseError);
        this.forgetUnconfirmedPause();
      } else {
        pause.failedAt = Date.now();
        pause.failures += 1;
        // A retry held back for the attempt before this one would go early.
        this.cancelOwedPauseRetry();
        this.watchForServer();
      }
      return pauseError || new Error("The pause did not reach the server.");
    }
  };

  /**
   * Retries the unconfirmed pause once the API is seen to answer after the last
   * failed attempt, and once that attempt's delay has passed.
   */
  private watchForServer() {
    if (this.stopWatchingForServer) {
      return;
    }
    const unsubscribe = useConnectivityStore.subscribe((connectivity) => {
      const pause = this.unconfirmedPause;
      if (
        pause &&
        connectivity.lastReachableAt !== null &&
        connectivity.lastReachableAt > pause.failedAt
      ) {
        this.retryOwedPauseWhenDue(pause);
      }
    });
    this.stopWatchingForServer = () => {
      unsubscribe();
      this.cancelOwedPauseRetry();
    };
  }

  private retryOwedPauseWhenDue(pause: UnconfirmedPause) {
    const waitMs = pause.failedAt + owedPauseRetryDelayMs(pause.failures) - Date.now();
    if (waitMs <= 0) {
      this.cancelOwedPauseRetry();
      void this.sendServerPause({ drainFirst: true });
      return;
    }
    if (this.owedPauseRetryTimerId) {
      return;
    }
    this.owedPauseRetryTimerId = setTimeout(() => {
      this.owedPauseRetryTimerId = null;
      if (this.unconfirmedPause === pause) {
        void this.sendServerPause({ drainFirst: true });
      }
    }, waitMs);
  }

  private cancelOwedPauseRetry() {
    if (this.owedPauseRetryTimerId) {
      clearTimeout(this.owedPauseRetryTimerId);
      this.owedPauseRetryTimerId = null;
    }
  }

  private forgetUnconfirmedPause() {
    this.unconfirmedPause = null;
    this.stopWatchingForServer?.();
    this.stopWatchingForServer = null;
  }

  /** Sends a pause the server has not received, before a resume. */
  private confirmUnconfirmedPause = async () => {
    await this.serverPauseAttempt;
    // Each attempt either settles the pause or reports why it could not.
    while (this.unconfirmedPause) {
      const error = await this.sendServerPause({ drainFirst: false });
      if (error) {
        throw error;
      }
    }
  };

  /** Whether closing the tab still has to tell the server about a pause. */
  private owesServerPause = () => Boolean(this.unconfirmedPause && this.runtime);

  /**
   * Stops this tab capturing once the server says the capture was resumed in
   * another tab or on another device (issue #570), or stopped (issue #590).
   *
   * Nothing this tab holds can join the recording any more, so its media, Web
   * Lock and uploader go, and it reads idle. The audio it had not uploaded
   * moves from the capture store to the audio kept for its owner to download
   * (issue #605).
   */
  private captureEndedElsewhere = async (runtime: ActiveRuntime | null, error: unknown) => {
    if (runtime && this.runtime !== runtime) {
      return;
    }
    const queuedSeconds = runtime?.uploader.pendingAudioSeconds() ?? 0;
    this.captureActionTicket += 1;
    if (runtime) {
      console.warn(
        isCaptureClosedError(error)
          ? "[capture] the recording was stopped elsewhere"
          : "[capture] the recording continued elsewhere",
        runtime.recordingId,
      );
      await runtime.recorder.stop({ emitTail: false }).catch(() => {});
      if (this.runtime !== runtime) {
        return;
      }
      await this.disposeRuntime();
    }
    clearPausedCaptureContext();
    this.resetCoverageTracking();
    this.setState({
      status: "idle",
      error: endedElsewhereMessage(error, queuedSeconds, runtime !== null),
      lastSequence: -1,
      elapsedSeconds: 0,
      recordingId: null,
      pausedRecording: null,
      runtimeActive: false,
      levels: DEFAULT_CAPTURE_LEVELS,
      finalizeRetry: null,
      stopStage: null,
      coverageWarning: null,
    });
    this.lifecycle.updateRecordingId(null);
    // Neither is awaited: a user action rejects straight after this, and its
    // caller skips its own toast only while the error above is still set. The
    // check that the refresh starts passes over audio still being set aside.
    void this.setAsideStoodDownAudio(runtime, error).catch((setAsideError: unknown) => {
      console.warn("[capture] could not set aside the audio this tab had not uploaded", setAsideError);
    });
    void this.refreshPausedRecording().catch(() => {});
  };

  /**
   * A CaptureDiscardedError when a 404 for `recordingId` means it is gone,
   * and null otherwise (issue #602).
   *
   * The server answers 404 too for a recording another account owns, and tabs
   * share the session cookie, so after a sign-in as someone else in another
   * tab this tab's requests answer 404 while its capture still exists. The
   * recording is gone only when `/users/me` names `ownerId`, the account the
   * capture belongs to, and the recording still answers 404 after that: the
   * two went out apart, and the owner may have signed back in between. Under
   * another account, a page that holds sign-in hears it, so its dialog opens
   * and the request waits for the owner, as after an ended session.
   */
  private captureGoneError = async (
    recordingId: RecordingId,
    ownerId: number | undefined,
    error: unknown,
  ): Promise<CaptureDiscardedError | null> => {
    if (getErrorStatus(error) !== 404 || ownerId === undefined) {
      return null;
    }
    const signedInAs = await getUserMe().catch(() => null);
    if (!signedInAs) {
      return null;
    }
    if (signedInAs.id !== ownerId) {
      if (useSessionStore.getState().heldInPlace) {
        noteSignedIn(signedInAs);
      }
      return null;
    }
    const stillMissing = await getRecording(recordingId).then(
      () => false,
      (lookupError: unknown) => getErrorStatus(lookupError) === 404,
    );
    return stillMissing ? new CaptureDiscardedError() : null;
  };

  /**
   * Runs a request for a capture, failing it with a CaptureDiscardedError
   * once a 404 is confirmed to mean the recording is gone. Inside
   * `retryAfterSignIn`, a 404 under another account then waits for the owner.
   */
  private forCapture = async <T>(
    recordingId: RecordingId,
    ownerId: number | undefined,
    request: () => Promise<T>,
  ): Promise<T> => {
    try {
      return await request();
    } catch (error: unknown) {
      throw (await this.captureGoneError(recordingId, ownerId, error)) ?? error;
    }
  };

  /**
   * The error a user action rejects with. When the server refused it because
   * the capture ended for this tab elsewhere, this tab stands down first.
   */
  private ifEndedElsewhere = async (
    error: unknown,
    runtime: ActiveRuntime | null,
  ): Promise<unknown> => {
    if (!isEndedForThisTab(error)) {
      return error;
    }
    const message = endedElsewhereMessage(
      error, runtime?.uploader.pendingAudioSeconds() ?? 0, runtime !== null);
    await this.captureEndedElsewhere(runtime, error);
    return new Error(this.state.error ?? message);
  };

  /**
   * Asks the backend how much audio it holds, and re-judges coverage.
   *
   * The server's figure is the one that counts: it is what was acknowledged
   * and decoded, and a segment the browser counted as sent but the server
   * quarantined as corrupt is not audio the meeting has.
   */
  private pollCapturedAudio = async () => {
    const recordingId = this.state.recordingId;
    if (!recordingId || this.state.status !== "recording") {
      return;
    }

    try {
      const recording = await getRecording(recordingId);
      const captured = recording.captured_audio_seconds;
      if (typeof captured !== "number") {
        return;
      }
      this.capturedAudioSeconds = captured;
      this.evaluateCoverage();
    } catch {
      // A failed poll is not evidence of anything. The connectivity monitor
      // already owns "is the backend reachable"; this one just goes quiet.
    }
  };

  /**
   * Classifies a shortfall, so the warning can say what to do about it.
   *
   * Deliberately conservative about blaming the tab. A page-freeze event or a
   * recorder-watchdog stall is direct evidence the browser stopped feeding the
   * recorder; an unreachable backend is direct evidence of the opposite. With
   * neither, `unknown` is honest, and the copy describes the gap without
   * diagnosing it. Blaming tab suspension by default sends people to check a
   * Chrome setting during an outage that is entirely server-side.
   */
  private classifyCoverageCause = (): CaptureCoverageCause => {
    if (!isReachable(useConnectivityStore.getState().status)) {
      this.lastUnreachableAt = Date.now();
      return "backend-unreachable";
    }
    if (this.sawCaptureFreeze) {
      return "tab-suspended";
    }
    // An outage that has just ended still explains the gap it left behind. It
    // ranks below a freeze, because a freeze is direct evidence the browser
    // stopped recording while an outage is evidence it did not.
    if (
      this.lastUnreachableAt !== null &&
      Date.now() - this.lastUnreachableAt <= COVERAGE_RECENT_OUTAGE_MS
    ) {
      return "backend-unreachable";
    }
    return "unknown";
  };

  private coverageMessage = (warning: CaptureCoverageWarning): string => {
    const captured = Math.round(warning.capturedSeconds / 60);
    const elapsed = Math.round(warning.elapsedSeconds / 60);
    const missing = Math.round(warning.missingSeconds / 60);
    const queued = Math.round(warning.queuedSeconds / 60);
    const headline =
      `Nojoin has ${captured} of ${elapsed} minutes of audio, so around ` +
      `${missing} minutes are missing. ` +
      (queued >= 1
        ? `A further ${queued} minutes are recorded and waiting to upload. `
        : "");

    if (warning.cause === "backend-unreachable") {
      return (
        headline +
        "Nojoin cannot reach the server at the moment. Recording is continuing, " +
        "and queued audio uploads when the connection returns."
      );
    }
    if (warning.cause === "tab-suspended") {
      return (
        headline +
        "This tab was suspended by the browser or the device slept, and audio " +
        "from that period was not recorded. Keep the Nojoin tab open and the " +
        "device awake."
      );
    }
    return (
      headline +
      "Keep the Nojoin tab open and the device awake, and check your connection " +
      "to the Nojoin server."
    );
  };

  /** Recorded audio the browser is still holding, measured from the queue. */
  private queuedAudioSeconds = (): number =>
    this.runtime?.uploader.pendingAudioSeconds() ?? 0;

  /**
   * Compares the audio the server holds against wall-clock recording time.
   */
  private evaluateCoverage = () => {
    if (this.state.status !== "recording") {
      return;
    }

    const capturedSeconds = this.capturedAudioSeconds;
    // Nothing to compare against until the first segment has been transcoded.
    // Silence beats guessing.
    if (capturedSeconds === null) {
      return;
    }

    const elapsedSeconds = this.state.elapsedSeconds;
    // What the browser is still holding is not missing. Subtracting the queue
    // is the difference between "the server stopped answering and your audio is
    // waiting" and "your meeting is being lost", which are the two readings of
    // the same arithmetic and only one of them is true during an outage.
    const queuedSeconds = this.queuedAudioSeconds();
    const missingSeconds = Math.max(
      0,
      elapsedSeconds - capturedSeconds - queuedSeconds,
    );
    if (
      elapsedSeconds <= 0 ||
      missingSeconds < COVERAGE_WARNING_MIN_MISSING_SECONDS ||
      missingSeconds / elapsedSeconds < COVERAGE_WARNING_MIN_RATIO
    ) {
      return;
    }

    const dismissedAt = this.state.coverageWarningDismissedAt;
    if (
      dismissedAt !== null &&
      missingSeconds < dismissedAt + COVERAGE_WARNING_REARM_SECONDS
    ) {
      return;
    }

    const warning: CaptureCoverageWarning = {
      capturedSeconds,
      elapsedSeconds,
      missingSeconds,
      queuedSeconds,
      cause: this.classifyCoverageCause(),
    };
    this.setState({ coverageWarning: warning, coverageWarningDismissedAt: null });

    const now = Date.now();
    if (now - this.lastCoverageNotifiedAt < COVERAGE_WARNING_INTERVAL_MS) {
      return;
    }

    this.lastCoverageNotifiedAt = now;
    console.warn("[capture] captured audio is behind elapsed time", warning);
    useNotificationStore.getState().addNotification({
      type: "warning",
      message: this.coverageMessage(warning),
    });
  };

  /**
   * Dismisses the coverage warning, remembering the shortfall it was showing.
   */
  dismissCoverageWarning = () => {
    const warning = this.state.coverageWarning;
    if (!warning) {
      return;
    }

    this.setState({
      coverageWarning: null,
      coverageWarningDismissedAt: warning.missingSeconds,
    });
  };

  private reportCoverageOnStop = (recording: Recording) => {
    const warning = this.state.coverageWarning;
    if (!warning) {
      return;
    }

    console.warn(
      "[capture] recording finalized with missing audio",
      recording.id,
      warning,
    );
    const captured = Math.round(warning.capturedSeconds / 60);
    const elapsed = Math.round(warning.elapsedSeconds / 60);
    useNotificationStore.getState().addNotification({
      type: "warning",
      message:
        `This recording holds ${captured} of ${elapsed} minutes of the session. ` +
        (warning.cause === "backend-unreachable"
          ? "Nojoin lost contact with the server during the meeting; anything " +
            "that finished uploading has been kept."
          : "The missing audio was not recorded."),
    });
  };

  /**
   * Says what the server left out of the recording, which nothing else will.
   * How much is known only for segments left out whole.
   */
  private reportDamagedAudio = (recording: Recording) => {
    const seconds = (recording.left_out_segments ?? 0) * CAPTURE_SEGMENT_SECONDS;
    const keptInPart = Boolean(recording.cut_short_segments);
    if (seconds === 0 && !keptInPart) {
      return;
    }

    const minutes = Math.round(seconds / 60);
    const amount = seconds < 90 ? `${seconds} seconds` : `${minutes} minutes`;
    const leftOut = `About ${amount} of this recording's audio were damaged and are left out.`;
    let message = `${leftOut} The rest is being processed.`;
    if (seconds === 0) {
      message =
        "Some of this recording's audio was damaged. Everything that could be read " +
        "is kept and is being processed.";
    } else if (keptInPart) {
      message =
        `${leftOut} More of it was damaged and is kept as far as it could be read. ` +
        "The rest is being processed.";
    }
    useNotificationStore
      .getState()
      .addNotification({ type: "warning", persistent: true, message });
  };

  private handlePageResume = () => {
    if (!this.runtime) {
      return;
    }

    // Advisory: the watchdog in the recorder is what actually restarts the
    // segment chain. This only records that a thaw happened, which is the
    // evidence that lets a shortfall be blamed on the tab rather than guessed at.
    console.warn("[capture] page resumed from a frozen state during capture");
    this.sawCaptureFreeze = true;
    this.evaluateCoverage();
  };

  private handleRecorderStall = (info: RecorderStallInfo) => {
    console.warn(
      "[capture] recorder stalled; restarting the segment chain",
      info,
    );
    // The recorder went quiet while still recording, which no network problem
    // can cause: segment production does not wait on uploads.
    this.sawCaptureFreeze = true;
    this.evaluateCoverage();
  };

  private finalizeRecordingWhenReady = async (
    recordingId: RecordingId,
    clientElapsedSeconds: number | undefined,
    epoch: number | undefined,
    ownerId: number | undefined,
  ) => {
    const maxAttempts = FINALIZE_RETRY_DELAYS_MS.length;
    try {
      for (let attempt = 0; ; attempt += 1) {
        try {
          return await retryAfterSignIn(() =>
            this.forCapture(recordingId, ownerId, () =>
              finalizeRecordingCapture(recordingId, { clientElapsedSeconds, epoch }),
            ),
          );

        } catch (error: unknown) {
          const detail = error instanceof AxiosError ? error.response?.data?.detail : null;
          const canRetry =
            error instanceof AxiosError &&
            error.response?.status === 409 &&
            detail === FINALIZE_UPLOAD_IN_PROGRESS_DETAIL &&
            attempt < maxAttempts;

          if (!canRetry) {
            throw error;
          }

          this.setState({
            finalizeRetry: { attempt: attempt + 1, maxAttempts },
          });
          await wait(FINALIZE_RETRY_DELAYS_MS[attempt]);
        }
      }
    } finally {
      this.setState({ finalizeRetry: null });
    }
  };

  private handleGuardedExit = async (request: {
    reason: "pagehide" | "beforeunload" | "route-change";
    useBeacon: boolean;
  }) => {
    if (!this.runtime || !this.state.recordingId) {
      return;
    }

    const recordingId = this.state.recordingId;
    const lastSequence = this.state.lastSequence;
    const epoch = this.runtime.epoch;
    // A pause made after an upload stall or a failed stop may not have
    // reached the server yet.
    const serverHoldsPause = this.state.status === "paused" && !this.owesServerPause();

    // Written before anything is awaited. This runs during an unload, so the
    // document can be torn down at the first yield and everything after it may
    // never execute. It is the only record of what this tab was capturing, and
    // discardEmptyInterruptedRecording needs its sequence count on the next
    // load to tell an interruption worth resuming from one worth clearing.
    // The epoch lets this tab take the capture straight back after a reload,
    // when the pause below never reached the server (issue #778).
    this.rememberPausedCapture({
      recordingId,
      lastSequence,
      epoch,
      persistedAt: Date.now(),
    });

    try {
      await this.runtime.recorder.stop({ emitTail: false });

      if (!serverHoldsPause) {
        const paused = request.useBeacon ? sendPauseBeacon(recordingId, epoch) : false;
        if (!paused) {
          const response = await pauseRecordingCapture(recordingId, { epoch });
          this.setState({
            lastSequence: Math.max(response.last_sequence, lastSequence),
            elapsedSeconds: Math.max(
              this.state.elapsedSeconds,
              this.recordedSeconds(recordingId, response.last_sequence),
            ),
          });
        }
      }
    } finally {
      await this.disposeRuntime();
      this.setState({
        status: "paused",
        recordingId,
        elapsedSeconds: this.state.elapsedSeconds,
        levels: DEFAULT_CAPTURE_LEVELS,
      });
      await this.refreshPausedRecording().catch(() => {});
    }
  };

  private releaseRuntimeMedia = async () => {
    const runtime = this.runtime;
    if (!runtime || runtime.mediaReleased) {
      return;
    }

    runtime.mediaReleased = true;
    this.stopElapsedTimer();
    runtime.waveform.stop();
    runtime.displayTracksCleanup?.();
    runtime.loopbackTracksCleanup?.();
    runtime.sources.release();
    await runtime.mixer.dispose();
    this.setState({ levels: DEFAULT_CAPTURE_LEVELS });
  };

  private disposeRuntime = async () => {
    if (!this.runtime) {
      return;
    }

    const runtime = this.runtime;
    this.forgetUnconfirmedPause();
    this.stopElapsedTimer();
    await this.releaseRuntimeMedia();
    this.runtime = null;
    runtime.uploader.dispose();
    runtime.releaseCaptureLock();
    this.setState({
      levels: DEFAULT_CAPTURE_LEVELS,
      runtimeActive: false,
      uploadQueue: EMPTY_UPLOAD_QUEUE,
    });
  };

  /** Clears everything tracked per-recording, so nothing carries over. */
  private resetCoverageTracking() {
    this.lastCoverageNotifiedAt = 0;
    this.capturedAudioSeconds = null;
    this.sawCaptureFreeze = false;
  }

  private startCoveragePoll() {
    this.stopCoveragePoll();
    // Fire once immediately so a resumed recording is judged against the audio
    // already banked, rather than waiting a full interval to notice a shortfall
    // that predates this session.
    void this.pollCapturedAudio();
    this.coveragePollTimerId = setInterval(() => {
      void this.pollCapturedAudio();
    }, COVERAGE_POLL_INTERVAL_MS);
  }

  private stopCoveragePoll() {
    if (this.coveragePollTimerId) {
      clearInterval(this.coveragePollTimerId);
      this.coveragePollTimerId = null;
    }
  }

  private noteSegmentLength(recordingId: RecordingId, sequence: number, seconds: number) {
    if (this.segmentLengthsOf !== recordingId) {
      this.segmentLengths.clear();
      this.segmentLengthsOf = recordingId;
    }
    this.segmentLengths.set(sequence, seconds);
  }

  private recordedSeconds(recordingId: RecordingId, lastSequence: number) {
    return recordedSecondsThrough(
      lastSequence,
      this.segmentLengthsOf === recordingId ? this.segmentLengths : undefined,
    );
  }

  private startElapsedTimer(initialElapsedSeconds: number) {
    this.stopElapsedTimer();
    this.startCoveragePoll();
    void this.wakeLock.acquire();
    this.elapsedTimerBaseSeconds = initialElapsedSeconds;
    this.elapsedTimerStartedAt = Date.now();
    this.setState({ elapsedSeconds: initialElapsedSeconds });
    this.elapsedTimerId = setInterval(() => {
      const elapsedSeconds =
        this.elapsedTimerBaseSeconds +
        Math.floor((Date.now() - this.elapsedTimerStartedAt) / 1_000);
      this.setState({ elapsedSeconds });
    }, 1_000);
  }

  private stopElapsedTimer() {
    this.stopCoveragePoll();
    void this.wakeLock.release();
    if (this.elapsedTimerId) {
      clearInterval(this.elapsedTimerId);
      this.elapsedTimerId = null;
    }
  }

  private setState(patch: Partial<CaptureState>) {
    this.state = { ...this.state, ...patch, ownedRecordingId: this.getOwnedRecordingId() };
    // A live capture, or a stop still sending audio, must outlive the session
    // ending: a refused request then asks for sign-in in place rather than
    // reloading to the sign-in page (issue #502).
    holdSignInInPlace(Boolean(this.runtime) || this.state.status === "finalizing");
    this.listeners.forEach((listener) => listener(this.state));
  }
}

export const createCaptureController = () => new CaptureController();
