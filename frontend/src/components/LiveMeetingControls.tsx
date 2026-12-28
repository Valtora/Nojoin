"use client";

import { ButtonBase } from '@/components/ui/nativeBases';
import { AlertTriangle, CloudUpload, Pause, Play, Square, Trash2, X } from "lucide-react";
import { useEffect, useState, type ReactNode } from "react";

import SpeakerCapField from "@/components/SpeakerCapField";
import { updateRecordingMaxSpeakers } from "@/lib/api";
import { useCapture, useCaptureState } from "@/lib/capture/CaptureProvider";
import { CaptureResumeSupersededError } from "@/lib/capture/shared";
import { useNotificationStore } from "@/lib/notificationStore";
import { useOnDepsChange } from "@/lib/useOnDepsChange";

import DiscardRecordingDialog from "./recordings/DiscardRecordingDialog";

interface LiveMeetingControlsProps {
  /**
   * `compact` is the rail's icon-only row, `full` the stacked card, and `bar`
   * the recording workspace's toolbar: one line carrying the state, the clock,
   * the transport and the speaker cap, so the columns beneath it keep their
   * width for the panels that need it.
   */
  size?: "compact" | "full" | "bar";
  onMeetingEnd?: () => void;
  onMeetingDiscard?: () => void;
  /** Extra controls for the `bar` variant, placed before the speaker cap. */
  barTrailing?: ReactNode;
  /**
   * Whether the server has this recording paused, from the recording page.
   * Another tab or device may be capturing it, and this tab's own capture
   * state, idle, would read "Paused 00:00" whatever the recording is doing.
   */
  serverPaused?: boolean;
  /**
   * Where the capture is on its audio timeline, in ms, as the page's audio
   * clock reads it from the server. The clock of a tab that is not capturing.
   */
  audioNow?: () => number | null;
  /**
   * The recovery dialog's Resume, for the `bar` variant of a tab that holds
   * this recording's recovery offer but no runtime, as after a reload. Without
   * it, Resume needs this tab's live tracks.
   */
  onResumeOffer?: () => void;
  /**
   * The recording's stored speaker cap, from the recording page. The field
   * starts on it and follows the page's copy, so a tab reloaded during the
   * capture shows the cap the server holds rather than auto-detect.
   */
  maxSpeakers?: number | null;
}

// Below this the queue is ordinary upload latency, a segment or two.
const UPLOAD_BACKLOG_NOTICE_SECONDS = 30;

// Floored to whole seconds before anything is split out of it. The captured
// figure comes from the server as a sum of segment durations in milliseconds,
// so it arrives fractional, and `seconds % 60` on 3011.1 renders as
// "50:11.099999999999909" in the coverage badge.
function formatTime(seconds: number) {
  const whole = Math.max(0, Math.floor(seconds));
  const h = Math.floor(whole / 3600);
  const m = Math.floor((whole % 3600) / 60);
  const s = whole % 60;
  if (h > 0) {
    return `${h}:${m.toString().padStart(2, "0")}:${s.toString().padStart(2, "0")}`;
  }
  return `${m.toString().padStart(2, "0")}:${s.toString().padStart(2, "0")}`;
}

export default function LiveMeetingControls({
  size = "full",
  onMeetingEnd,
  onMeetingDiscard,
  barTrailing,
  serverPaused,
  audioNow,
  onResumeOffer,
  maxSpeakers: storedMaxSpeakers = null,
}: LiveMeetingControlsProps) {
  const {
    cancel,
    controller,
    pause,
    recordingId,
    ownedRecordingId,
    pausedRecording,
    putAwayOfferId,
    resume,
    runtimeActive,
    status,
    stop,
    stopStage,
  } = useCapture();
  const elapsedSeconds = useCaptureState((state) => state.elapsedSeconds);
  const uploadQueue = useCaptureState((state) => state.uploadQueue);

  const { addNotification } = useNotificationStore();
  const isRecording = status === "recording";
  // A conflict's ID is not ownership. A retained runtime can retry a failed
  // stop, and an eligible recovery offer can finish without browser tracks.
  const transportDisabled = !runtimeActive || status === "finalizing";
  const canControl = Boolean(recordingId &&
    (ownedRecordingId === recordingId || pausedRecording?.id === recordingId));
  const stopDisabled = status === "finalizing" || !canControl;
  // An offer is resumed as the dialog does it, sharing again, so it needs no
  // tracks. So is what a failed stop left once the user put its offer away.
  const resumesOffer = Boolean(onResumeOffer && !runtimeActive && canControl &&
    (pausedRecording?.id === recordingId || putAwayOfferId === recordingId));
  const barResumeDisabled = resumesOffer ? status === "finalizing" : transportDisabled;
  // Any tab can open the recording page; only one captures. The others show
  // the server's state, "Live" rather than "Recording" since nothing records
  // here, and the server's audio timeline, which every device reads alike and
  // which stands still while paused, rather than this tab's idle 00:00.
  const capturedElsewhere = !canControl && serverPaused !== undefined;
  const showsRecording = capturedElsewhere ? !serverPaused : isRecording;
  // The timer's state change both re-renders and carries the reading: a bare
  // call during render is one the React Compiler may cache.
  const [observedMs, setObservedMs] = useState(() => audioNow?.() ?? null);
  useEffect(() => {
    if (!capturedElsewhere || !audioNow) return;
    const timer = setInterval(() => setObservedMs(audioNow()), 1000);
    return () => clearInterval(timer);
  }, [capturedElsewhere, audioNow]);
  const clockSeconds = capturedElsewhere
    ? observedMs === null ? null : observedMs / 1000
    : elapsedSeconds;

  // Only final processing reads the cap, once the capture stops, so it stays
  // editable for the whole recording and the value set at stop is the one
  // used. Live labels ignore it. A commit shows at once; the stored value
  // takes over again whenever the page's copy of the recording changes.
  const [maxSpeakers, setMaxSpeakers] = useState<number | null>(storedMaxSpeakers);
  useOnDepsChange([storedMaxSpeakers], () => setMaxSpeakers(storedMaxSpeakers));

  const handleMaxSpeakersCommit = async (next: number | null) => {
    const previous = maxSpeakers;
    setMaxSpeakers(next);
    if (!recordingId) {
      return;
    }
    try {
      await updateRecordingMaxSpeakers(recordingId, next);
    } catch (err: unknown) {
      setMaxSpeakers(previous);
      addNotification({
        type: "error",
        message:
          err instanceof Error && err.message
            ? err.message
            : "Failed to update the speaker limit.",
      });
    }
  };

  // Inline during capture: the value is at most two characters, and a
  // full-width field would push the transcript panel down.
  const speakerCapField = (
    <SpeakerCapField
      value={maxSpeakers}
      onCommit={handleMaxSpeakersCommit}
      disabled={transportDisabled || !recordingId}
      // The bar takes the standard control height: `compact` is the rail's
      // icon-only row, and this is a toolbar with room for a normal field.
      size={size === "compact" ? "compact" : "full"}
      layout="inline"
      liveHint
      idPrefix={`live-speaker-cap-${size}`}
    />
  );

  const [confirmingDiscard, setConfirmingDiscard] = useState(false);
  const askDiscard = () => setConfirmingDiscard(true);

  const handleDiscard = async () => {
    try {
      await cancel();
    } catch (err: unknown) {
      if (!controller.getState().error) {
        addNotification({
          type: "error",
          message:
            err instanceof Error && err.message
              ? err.message
              : "Failed to discard the browser recording.",
        });
      }
      return;
    }
    if (onMeetingDiscard) {
      setTimeout(onMeetingDiscard, 300);
    }
  };
  const discardDialog = (
    <DiscardRecordingDialog
      isOpen={confirmingDiscard}
      onClose={() => setConfirmingDiscard(false)}
      onConfirm={() => void handleDiscard()}
    />
  );

  const sendCommand = async (command: "stop" | "pause" | "resume") => {
    try {
      if (command === "pause") {
        await pause();
        return { ok: true };
      }

      if (command === "resume") {
        await resume();
        return { ok: true };
      }

      return await stop();
    } catch (err: unknown) {
      // The Stop or Discard that overtook a Resume reports its own outcome.
      if (!(err instanceof CaptureResumeSupersededError) && !controller.getState().error) {
        addNotification({
          type: "error",
          message:
            err instanceof Error && err.message
              ? err.message
              : `Failed to ${command} the browser recording.`,
        });
      }
      return null;
    }
  };

  const handleStop = async () => {
    const result = await sendCommand("stop");
    if (result) {
      if (onMeetingEnd) {
        setTimeout(onMeetingEnd, 300);
      }
    }
  };

  // A stop can spend minutes sending queued audio, and calling that "Paused"
  // made a working stop look stuck (issue #417).
  const isFinalizing = status === "finalizing";
  const statusLabel = isFinalizing
    ? stopStage === "flushing-uploads" && uploadQueue.segments > 0
      ? "Uploading"
      : "Finishing"
    : !showsRecording
      ? "Paused"
      : capturedElsewhere
        ? "Live"
        : "Recording";

  if (size === "compact") {
    return (
      <div className="space-y-2">
        <div className="flex items-center gap-2">
          <div className="flex flex-1 items-center gap-2 rounded-xl border border-status-danger-border bg-status-danger-bg px-3 py-2 text-status-danger-fg">
            <span
              className={`inline-block h-2 w-2 rounded-full bg-danger ${showsRecording ? "animate-pulse" : ""}`}
            />
            <span className="text-xs font-semibold uppercase tracking-[0.14em]">
              {statusLabel}
            </span>
            {clockSeconds === null ? null : (
              <span className="ml-auto font-mono text-sm font-semibold text-foreground">
                {formatTime(clockSeconds)}
              </span>
            )}
          </div>
          {isRecording ? (
            <ButtonBase
              data-ui-fill="card"
              data-ui-border="full" chrome="action"
              type="button"
              onClick={() => sendCommand("pause")}
              disabled={transportDisabled}
              className="rounded-xl border border-control-border bg-surface-card p-2 text-contrast-muted transition-colors hover:border-action-border hover:text-action-text disabled:cursor-not-allowed disabled:opacity-50"
              title="Pause recording"
              aria-label="Pause recording"
            >
              <Pause className="h-4 w-4" />
            </ButtonBase>
          ) : (
            <ButtonBase
              data-ui-fill="card"
              data-ui-border="full" chrome="action"
              type="button"
              onClick={() => sendCommand("resume")}
              disabled={transportDisabled}
              className="rounded-xl border border-control-border bg-surface-card p-2 text-contrast-muted transition-colors hover:border-action-border hover:text-action-text disabled:cursor-not-allowed disabled:opacity-50"
              title="Resume recording"
              aria-label="Resume recording"
            >
              <Play className="h-4 w-4" />
            </ButtonBase>
          )}
          <ButtonBase
            data-ui-fill="status-danger"
            data-ui-hover="status-danger" chrome="action"
            type="button"
            onClick={handleStop}
            disabled={stopDisabled}
            className="rounded-xl bg-status-danger-bg p-2 text-foreground transition-colors hover:bg-status-danger-bg disabled:cursor-not-allowed disabled:opacity-50"
            title="Stop recording"
            aria-label="Stop recording"
          >
            <Square className="h-4 w-4 fill-current" />
          </ButtonBase>
          <ButtonBase
            data-ui-fill="card"
            data-ui-hover="status-danger"
            data-ui-border="full" chrome="action"
            type="button"
            onClick={askDiscard}
            disabled={stopDisabled}
            className="rounded-xl border border-status-danger-border bg-surface-card p-2 text-status-danger-fg transition-colors hover:bg-status-danger-bg disabled:cursor-not-allowed disabled:opacity-50"
            title="Discard recording"
            aria-label="Discard recording"
          >
            <Trash2 className="h-4 w-4" />
          </ButtonBase>
        </div>
        <CaptureNotices />
        {speakerCapField}
        {discardDialog}
      </div>
    );
  }

  if (size === "bar") {
    // The transport shares the row's slack rather than sitting at its intrinsic
    // width, capped so the buttons never grow absurdly wide.
    const barButtonClass =
      "inline-flex h-10 min-w-[7rem] flex-1 items-center justify-center gap-2 rounded-lg px-4 text-sm font-semibold transition-colors disabled:cursor-not-allowed disabled:opacity-50";

    return (
      <div className="flex flex-col gap-3">
        <div className="flex flex-wrap items-center gap-x-4 gap-y-3">
          <div className="density-surface-panel flex shrink-0 items-center gap-3 bg-status-danger-bg px-3 py-1.5 text-status-danger-fg">
            <span
              className={`h-2.5 w-2.5 rounded-full bg-danger ${showsRecording ? "animate-pulse" : ""}`}
            />
            <span className="text-xs font-semibold uppercase tracking-[0.16em]">
              {statusLabel}
            </span>
            {clockSeconds === null ? null : (
              <span className="font-mono text-xl font-semibold tabular-nums text-foreground">
                {formatTime(clockSeconds)}
              </span>
            )}
          </div>

          {/* The floor stops the transport being squeezed beside the clock,
              but never reaches past the card: a 360px phone leaves it about
              17rem (#538). */}
          <div className="flex min-w-[min(18rem,100%)] max-w-[34rem] flex-1 flex-wrap items-center gap-2">
            {/* Nothing to pause or resume here while another tab records it. */}
            {capturedElsewhere && showsRecording ? null : isRecording ? (
              <ButtonBase
                data-ui-fill="card"
                data-ui-border="full" chrome="action"
                type="button"
                onClick={() => sendCommand("pause")}
                disabled={transportDisabled}
                className={`${barButtonClass} border border-control-border bg-surface-card text-contrast-muted hover:border-action-border hover:text-action-text`}
                title="Pause recording"
              >
                <Pause className="h-4 w-4" />
                Pause
              </ButtonBase>
            ) : (
              <ButtonBase
                data-ui-fill="card"
                data-ui-border="full" chrome="action"
                type="button"
                onClick={resumesOffer ? onResumeOffer : () => sendCommand("resume")}
                disabled={barResumeDisabled}
                className={`${barButtonClass} border border-control-border bg-surface-card text-contrast-muted hover:border-action-border hover:text-action-text`}
                title="Resume recording"
              >
                <Play className="h-4 w-4" />
                Resume
              </ButtonBase>
            )}

            <ButtonBase
              data-ui-fill="status-danger"
              data-ui-hover="status-danger" chrome="action"
              type="button"
              onClick={handleStop}
              disabled={stopDisabled}
              className={`${barButtonClass} bg-status-danger-bg text-foreground hover:bg-status-danger-bg`}
              title="Stop recording"
            >
              <Square className="h-4 w-4 fill-current" />
              Stop
            </ButtonBase>

            <ButtonBase
              data-ui-fill="card"
              data-ui-hover="status-danger"
              data-ui-border="full" chrome="action"
              type="button"
              onClick={askDiscard}
              disabled={stopDisabled}
              className={`${barButtonClass} border border-status-danger-border bg-surface-card text-status-danger-fg hover:bg-status-danger-bg`}
              title="Discard recording"
            >
              <Trash2 className="h-4 w-4" />
              Discard
            </ButtonBase>
          </div>

          {/* Attach Docs and the speaker cap together are wider than the card
              on a phone (#538), so they wrap. The row places this group by its
              full width, so it moves to a line of its own before its contents
              wrap. */}
          <div className="flex flex-wrap items-center gap-3">
            {barTrailing}
            {speakerCapField}
          </div>
        </div>

        <CaptureNotices />
        {discardDialog}
      </div>
    );
  }

  return (
    <div className="space-y-3">
      <div className="density-surface-panel flex items-center justify-between gap-4 border border-status-danger-border bg-status-danger-bg px-4 py-4 text-status-danger-fg">
        <div className="flex items-center gap-3">
          <div
            className={`h-2.5 w-2.5 rounded-full bg-danger ${showsRecording ? "animate-pulse" : ""}`}
          />
          <span className="text-sm font-semibold uppercase tracking-[0.16em]">
            {statusLabel}
          </span>
        </div>
        {clockSeconds === null ? null : (
          <span className="font-mono text-3xl font-semibold text-foreground">
            {formatTime(clockSeconds)}
          </span>
        )}
      </div>

      <div className="flex flex-wrap gap-3">
        {isRecording ? (
          <ButtonBase
            data-ui-fill="card"
            data-ui-border="full" chrome="action"
            type="button"
            onClick={() => sendCommand("pause")}
            disabled={transportDisabled}
            className="density-control-lg inline-flex flex-1 items-center justify-center gap-2 rounded-2xl border border-control-border bg-surface-card px-4 py-3 text-sm font-semibold text-contrast-muted transition-colors hover:border-action-border hover:text-action-text disabled:cursor-not-allowed disabled:opacity-50"
            title="Pause recording"
          >
            <Pause className="h-4 w-4" />
            Pause
          </ButtonBase>
        ) : (
          <ButtonBase
            data-ui-fill="card"
            data-ui-border="full" chrome="action"
            type="button"
            onClick={() => sendCommand("resume")}
            disabled={transportDisabled}
            className="density-control-lg inline-flex flex-1 items-center justify-center gap-2 rounded-2xl border border-control-border bg-surface-card px-4 py-3 text-sm font-semibold text-contrast-muted transition-colors hover:border-action-border hover:text-action-text disabled:cursor-not-allowed disabled:opacity-50"
            title="Resume recording"
          >
            <Play className="h-4 w-4" />
            Resume
          </ButtonBase>
        )}

        <ButtonBase
          data-ui-fill="status-danger"
          data-ui-hover="status-danger" chrome="action"
          type="button"
          onClick={handleStop}
          disabled={stopDisabled}
          className="density-control-lg inline-flex flex-1 items-center justify-center gap-2 rounded-2xl bg-status-danger-bg px-4 py-3 text-sm font-semibold text-foreground transition-colors hover:bg-status-danger-bg disabled:cursor-not-allowed disabled:opacity-50"
          title="Stop recording"
        >
          <Square className="h-4 w-4 fill-current" />
          Stop
        </ButtonBase>

        <ButtonBase
          data-ui-fill="card"
          data-ui-hover="status-danger"
          data-ui-border="full" chrome="action"
          type="button"
          onClick={askDiscard}
          disabled={stopDisabled}
          className="density-control-lg inline-flex flex-1 items-center justify-center gap-2 rounded-2xl border border-status-danger-border bg-surface-card px-4 py-3 text-sm font-semibold text-status-danger-fg transition-colors hover:bg-status-danger-bg disabled:cursor-not-allowed disabled:opacity-50"
          title="Discard recording"
        >
          <Trash2 className="h-4 w-4" />
          Discard
        </ButtonBase>
      </div>

      <CaptureNotices />
      {speakerCapField}
      {discardDialog}
    </div>
  );
}

/**
 * The upload backlog and capture coverage notices of a running capture, shown
 * with its controls and, while it runs, under the recordings list's status.
 */
export function CaptureNotices() {
  const { coverageWarning, dismissCoverageWarning, status } = useCapture();
  const uploadQueue = useCaptureState((state) => state.uploadQueue);
  const isFinalizing = status === "finalizing";
  const showUploadBacklog = isFinalizing
    ? uploadQueue.segments > 0
    : uploadQueue.seconds >= UPLOAD_BACKLOG_NOTICE_SECONDS;
  const uploadBacklogNotice = showUploadBacklog ? (
    <div
      className="density-surface-panel flex items-start gap-2 border border-status-info-border bg-status-info-bg px-3 py-2 text-xs text-status-info-fg"
      role="status"
    >
      <CloudUpload className="mt-0.5 h-3.5 w-3.5 shrink-0" />
      <span className="flex-1">
        {isFinalizing ? (
          <>
            <span className="font-semibold">
              Uploading the last {formatTime(uploadQueue.seconds)} of audio
            </span>{" "}
            before processing starts. Keep this tab open until it finishes.
          </>
        ) : (
          <>
            <span className="font-semibold">
              Uploads are {formatTime(uploadQueue.seconds)} behind.
            </span>{" "}
            The audio is kept in this browser and sent as the connection allows,
            so keep this tab open.
          </>
        )}
      </span>
    </div>
  ) : null;

  // The timer is wall clock, so it keeps counting whether or not audio is
  // reaching the server. This badge appears only when the two diverge, naming
  // what the server actually holds rather than quietly overstating the
  // recording (issue #166).
  //
  // The cause comes from the controller, which has the evidence to tell a
  // suspended tab from an unreachable backend.
  const coverageBadge = coverageWarning ? (
    <div
      className="density-surface-panel flex items-start gap-2 border border-status-warning-border bg-status-warning-bg px-3 py-2 text-xs text-status-warning-fg"
      role="status"
    >
      <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
      <span className="flex-1">
        <span className="font-semibold">
          {formatTime(coverageWarning.capturedSeconds)} captured
        </span>{" "}
        of {formatTime(coverageWarning.elapsedSeconds)} elapsed.{" "}
        {coverageWarning.queuedSeconds > 0 ? (
          <>
            Another {formatTime(coverageWarning.queuedSeconds)} is recorded and
            waiting to upload.{" "}
          </>
        ) : null}
        {coverageWarning.cause === "backend-unreachable"
          ? "Nojoin cannot reach the server at the moment. Recording is continuing, and queued audio uploads when the connection returns."
          : coverageWarning.cause === "tab-suspended"
            ? "Audio is being lost because this tab is being suspended. Keep the Nojoin tab open and the device awake."
            : "Keep the Nojoin tab open and the device awake, and check your connection to the Nojoin server."}
      </span>
      <ButtonBase
        type="button"
        onClick={dismissCoverageWarning}
        className="-mr-1 -mt-1 shrink-0 rounded p-1 text-status-warning-fg/70 transition-colors hover:bg-status-warning-border/40 hover:text-status-warning-fg"
        aria-label="Dismiss the capture coverage warning"
      >
        <X className="h-3.5 w-3.5" />
      </ButtonBase>
    </div>
  ) : null;

  return (
    <>
      {coverageBadge}
      {uploadBacklogNotice}
    </>
  );
}
