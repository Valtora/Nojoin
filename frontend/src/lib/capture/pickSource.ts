import {
  DEFAULT_CAPTURE_SETTINGS,
  type CaptureDisplaySurface,
  type CaptureMode,
  type CaptureSettings,
} from "./shared";
import { LoopbackDeviceError, assertSeparateInputs, openLoopbackDevice } from "./loopbackDevice";
import {
  describeCaptureSettings,
  describeTrack,
  isTrustedMicrophoneListing,
  listAvailableMicrophones,
  type CaptureSourceReportSnapshot,
} from "./sourceReport";

export type PickSourceErrorCode =
  | "display_cancelled"
  | "display_denied"
  | "microphone_denied"
  | "selected_microphone_unavailable"
  | "microphone_mismatch"
  | "missing_display_audio"
  | "loopback_device_unset"
  | "loopback_device_unavailable"
  | "loopback_device_failed"
  | "unsupported";

export class PickSourceError extends Error {
  code: PickSourceErrorCode;
  captureReport: CaptureSourceReportSnapshot | null;
  /** For `missing_display_audio`, what the user shared, when the browser said. */
  displaySurface: CaptureDisplaySurface | null;

  constructor(
    code: PickSourceErrorCode,
    message: string,
    captureReport: CaptureSourceReportSnapshot | null = null,
    displaySurface: CaptureDisplaySurface | null = null,
  ) {
    super(message);
    this.message = message;
    this.code = code;
    this.captureReport = captureReport;
    this.displaySurface = displaySurface;
    this.name = "PickSourceError";
    Object.setPrototypeOf(this, PickSourceError.prototype);
  }
}

export interface PickSourceOptions {
  mode?: CaptureMode;
  microphoneDeviceId?: string | null;
  /** Its `loopbackDeviceId` is the audio device `loopback_device` records (issue #793). */
  settings: CaptureSettings;
  mediaDevices?: MediaDevices;
}

export interface PickedCaptureSources {
  mode: CaptureMode;
  displayStream: MediaStream | null;
  /** The audio device recorded on channel 0 under `loopback_device`; replaced if it is reopened. */
  loopbackStream: MediaStream | null;
  microphoneStream: MediaStream;
  captureReport: CaptureSourceReportSnapshot;
  release: () => void;
}

const stopTracks = (stream: MediaStream | null | undefined) => {
  if (!stream) {
    return;
  }

  stream.getTracks().forEach((track) => track.stop());
};

const isDisplayCaptureCancellation = (error: unknown) => {
  if (!error || typeof error !== "object") {
    return false;
  }

  const candidate = error as Partial<DOMException> & { message?: unknown };
  const name = typeof candidate.name === "string" ? candidate.name : "";
  const message =
    typeof candidate.message === "string"
      ? candidate.message.toLowerCase()
      : "";

  // Chromium refuses with NotAllowedError for a Cancel in the picker and for
  // an operating system that denies screen recording, such as macOS without
  // the permission. Only the message tells them apart, and the second needs
  // the user to change a setting rather than pick again (issue #958).
  if (message.includes("by system")) {
    return false;
  }

  return (
    name === "AbortError" ||
    name === "NotAllowedError" ||
    message.includes("permission denied by user") ||
    message.includes("cancelled before the recording started")
  );
};

const DISPLAY_SURFACES: readonly CaptureDisplaySurface[] = ["browser", "window", "monitor"];

const readDisplaySurface = (stream: MediaStream): CaptureDisplaySurface | null => {
  const track = stream.getVideoTracks?.()[0];
  const surface =
    typeof track?.getSettings === "function" ? track.getSettings().displaySurface : undefined;
  return DISPLAY_SURFACES.includes(surface as CaptureDisplaySurface)
    ? (surface as CaptureDisplaySurface)
    : null;
};

const isUnavailableDeviceError = (error: unknown) => {
  if (!error || typeof error !== "object") {
    return false;
  }

  const candidate = error as Partial<DOMException> & { message?: unknown };
  const name = typeof candidate.name === "string" ? candidate.name : "";
  const message =
    typeof candidate.message === "string"
      ? candidate.message.toLowerCase()
      : "";

  return (
    name === "NotFoundError" ||
    name === "OverconstrainedError" ||
    message.includes("not found") ||
    message.includes("requested device not found") ||
    message.includes("could not start video source")
  );
};

const buildCaptureReportSnapshot = (options: {
  mode: CaptureMode;
  requestedMicrophoneDeviceId: string | null;
  requestedMicrophoneLabel: string | null;
  availableMicrophones: Awaited<ReturnType<typeof listAvailableMicrophones>>;
  displayStream: MediaStream | null;
  loopbackStream?: MediaStream | null;
  microphoneStream: MediaStream | null;
  settings: CaptureSettings;
  notes?: string[];
}): CaptureSourceReportSnapshot => {
  const loopbackDeviceId =
    options.mode === "loopback_device" ? options.settings.loopbackDeviceId : null;
  return {
    mode: options.mode,
    requested_microphone_device_id: options.requestedMicrophoneDeviceId,
    requested_microphone_label: options.requestedMicrophoneLabel,
    available_microphones: options.availableMicrophones,
    requested_loopback_device_id: loopbackDeviceId,
    requested_loopback_label: loopbackDeviceId
      ? options.availableMicrophones.find((device) => device.device_id === loopbackDeviceId)?.label ?? null
      : null,
    browser_microphone_track: describeTrack(
      options.microphoneStream?.getAudioTracks()[0],
    ),
    browser_display_audio_track: describeTrack(
      options.displayStream?.getAudioTracks()[0],
    ),
    browser_display_video_track: describeTrack(
      options.displayStream?.getVideoTracks?.()[0],
    ),
    browser_loopback_track: describeTrack(options.loopbackStream?.getAudioTracks()[0]),
    shared_audio_available:
      (options.displayStream?.getAudioTracks().length ?? 0) > 0 ||
      (options.loopbackStream?.getAudioTracks().length ?? 0) > 0,
    ...describeCaptureSettings(options.settings),
    notes: [...(options.notes ?? [])],
  };
};

const LOOPBACK_FAILURE_CODES: Record<LoopbackDeviceError["failure"], PickSourceErrorCode> = {
  unset: "loopback_device_unset",
  unavailable: "loopback_device_unavailable",
  same_as_microphone: "loopback_device_failed",
  opened_as_microphone: "loopback_device_failed",
  denied: "loopback_device_failed",
  busy: "loopback_device_failed",
  mismatch: "loopback_device_failed",
  failed: "loopback_device_failed",
};

const readMediaDevices = (
  mode: CaptureMode,
  mediaDevices?: MediaDevices,
) => {
  const resolvedMediaDevices = mediaDevices ?? navigator.mediaDevices;
  if (
    !resolvedMediaDevices?.getUserMedia ||
    (mode === "shared_audio" && !resolvedMediaDevices.getDisplayMedia)
  ) {
    throw new PickSourceError(
      "unsupported",
      "This browser does not expose the media capture APIs required for recording.",
    );
  }

  return resolvedMediaDevices;
};

export const pickCaptureSource = async (
  options: PickSourceOptions = { settings: DEFAULT_CAPTURE_SETTINGS },
): Promise<PickedCaptureSources> => {
  const mode = options.mode ?? "shared_audio";
  const mediaDevices = readMediaDevices(mode, options.mediaDevices);
  let displayStream: MediaStream | null = null;
  let loopbackStream: MediaStream | null = null;
  let microphoneStream: MediaStream | null = null;
  let availableMicrophones = [] as Awaited<
    ReturnType<typeof listAvailableMicrophones>
  >;
  try {
    availableMicrophones = await listAvailableMicrophones(mediaDevices);
  } catch {
    availableMicrophones = [];
  }

  const requestedMicrophoneLabel =
    availableMicrophones.find(
      (device) => device.device_id === options.microphoneDeviceId,
    )?.label ?? null;

  // Only a listing with real ids can refuse up front. Blank-id placeholders, and
  // an empty list (enumeration may have failed), leave the decision to the
  // exact getUserMedia request below.
  const listedMicrophoneIds = availableMicrophones.map(
    (device) => device.device_id,
  );
  if (
    options.microphoneDeviceId &&
    listedMicrophoneIds.length > 0 &&
    isTrustedMicrophoneListing(listedMicrophoneIds) &&
    !listedMicrophoneIds.includes(options.microphoneDeviceId)
  ) {
    throw new PickSourceError(
      "selected_microphone_unavailable",
      "The selected microphone is not available to the browser. Choose another microphone in Settings > Recording before starting the recording.",
      buildCaptureReportSnapshot({
        mode,
        requestedMicrophoneDeviceId: options.microphoneDeviceId,
        requestedMicrophoneLabel,
        availableMicrophones,
        displayStream: null,
        microphoneStream: null,
        settings: options.settings,
        notes: ["selected_microphone_missing_from_enumerated_devices"],
      }),
    );
  }

  if (mode === "shared_audio") {
    try {
      displayStream = await mediaDevices.getDisplayMedia({
        video: true,
        audio: true,
        systemAudio: "include",
        windowAudio: "system",
        selfBrowserSurface: "include",
        surfaceSwitching: "include",
      } as DisplayMediaStreamOptions & Record<string, unknown>);

    } catch (error: unknown) {
      if (isDisplayCaptureCancellation(error)) {
        throw new PickSourceError(
          "display_cancelled",
          "Display capture was cancelled before the recording started.",
          buildCaptureReportSnapshot({
            mode,
            requestedMicrophoneDeviceId: options.microphoneDeviceId ?? null,
            requestedMicrophoneLabel,
            availableMicrophones,
            displayStream: null,
            microphoneStream: null,
            settings: options.settings,
            notes: ["display_picker_cancelled"],
          }),
        );
      }

      throw new PickSourceError(
        "display_denied",
        error instanceof Error
          ? error.message
          : "Display capture permission was denied before the recording started.",
        buildCaptureReportSnapshot({
          mode,
          requestedMicrophoneDeviceId: options.microphoneDeviceId ?? null,
          requestedMicrophoneLabel,
          availableMicrophones,
          displayStream: null,
          microphoneStream: null,
          settings: options.settings,
          notes: ["display_capture_denied"],
        }),
      );
    }
  }

  // A share without sound would record the microphone alone while the user
  // believes the meeting is captured. Nothing reports whether a share will
  // carry sound before it is made, but one without an audio track is known
  // now, before the microphone is asked for (issue #958).
  if (displayStream && displayStream.getAudioTracks().length === 0) {
    const captureReport = buildCaptureReportSnapshot({
      mode,
      requestedMicrophoneDeviceId: options.microphoneDeviceId ?? null,
      requestedMicrophoneLabel,
      availableMicrophones,
      displayStream,
      microphoneStream: null,
      settings: options.settings,
      notes: ["display_capture_without_audio"],
    });
    const displaySurface = readDisplaySurface(displayStream);
    stopTracks(displayStream);
    throw new PickSourceError(
      "missing_display_audio",
      "The share has no sound, so only the microphone would be recorded.",
      captureReport,
      displaySurface,
    );
  }

  // The audio device opens before the microphone, as a share does, so a
  // device that has gone is known before anything else is asked for.
  if (mode === "loopback_device") {
    try {
      loopbackStream = await openLoopbackDevice({
        deviceId: options.settings.loopbackDeviceId,
        microphoneDeviceId: options.microphoneDeviceId ?? null,
        mediaDevices,
        inputs: availableMicrophones,
      });
    } catch (error: unknown) {
      if (!(error instanceof LoopbackDeviceError)) {
        throw error;
      }
      throw new PickSourceError(
        LOOPBACK_FAILURE_CODES[error.failure],
        error.message,
        buildCaptureReportSnapshot({
          mode,
          requestedMicrophoneDeviceId: options.microphoneDeviceId ?? null,
          requestedMicrophoneLabel,
          availableMicrophones,
          displayStream: null,
          microphoneStream: null,
          settings: options.settings,
          notes: [`loopback_device_${error.failure}`],
        }),
      );
    }
  }

  try {
    microphoneStream = await mediaDevices.getUserMedia({
      audio: {
        deviceId: options.microphoneDeviceId
          ? { exact: options.microphoneDeviceId }
          : undefined,
        echoCancellation: options.settings.echoCancellation,
        noiseSuppression: options.settings.noiseSuppression,
        autoGainControl: options.settings.autoGainControl,
      },
    });

  } catch (error: unknown) {
    stopTracks(displayStream);
    stopTracks(loopbackStream);
    const selectedDeviceUnavailable =
      Boolean(options.microphoneDeviceId) && isUnavailableDeviceError(error);
    throw new PickSourceError(
      selectedDeviceUnavailable
        ? "selected_microphone_unavailable"
        : "microphone_denied",
      selectedDeviceUnavailable
        ? "The selected microphone is not available to the browser. Choose another microphone in Settings > Recording before starting the recording."
        : error instanceof Error
          ? error.message
          : "Microphone capture was cancelled before the recording started.",
      buildCaptureReportSnapshot({
        mode,
        requestedMicrophoneDeviceId: options.microphoneDeviceId ?? null,
        requestedMicrophoneLabel,
        availableMicrophones,
        displayStream,
        loopbackStream,
        microphoneStream: null,
        settings: options.settings,
        notes: [
          selectedDeviceUnavailable
            ? "selected_microphone_rejected_by_getUserMedia"
            : "microphone_capture_denied",
        ],
      }),
    );
  }

  const microphoneTrack = microphoneStream.getAudioTracks()[0] ?? null;
  const microphoneSettings =
    typeof microphoneTrack?.getSettings === "function"
      ? microphoneTrack.getSettings()
      : undefined;
  const actualMicrophoneDeviceId =
    typeof microphoneSettings?.deviceId === "string"
      ? microphoneSettings.deviceId
      : null;
  if (
    options.microphoneDeviceId &&
    actualMicrophoneDeviceId &&
    actualMicrophoneDeviceId !== options.microphoneDeviceId
  ) {
    const captureReport = buildCaptureReportSnapshot({
      mode,
      requestedMicrophoneDeviceId: options.microphoneDeviceId,
      requestedMicrophoneLabel,
      availableMicrophones,
      displayStream,
      loopbackStream,
      microphoneStream,
      settings: options.settings,
      notes: ["microphone_device_id_mismatch_after_grant"],
    });
    stopTracks(displayStream);
    stopTracks(loopbackStream);
    stopTracks(microphoneStream);
    throw new PickSourceError(
      "microphone_mismatch",
      "The browser did not grant the selected microphone. Recording was stopped to avoid using the wrong input.",
      captureReport,
    );
  }

  // Only now can a microphone left at System default show it opened the audio
  // device's own input (#1163).
  try {
    assertSeparateInputs(microphoneStream, loopbackStream);
  } catch (error: unknown) {
    if (!(error instanceof LoopbackDeviceError)) {
      throw error;
    }
    const captureReport = buildCaptureReportSnapshot({
      mode,
      requestedMicrophoneDeviceId: options.microphoneDeviceId ?? null,
      requestedMicrophoneLabel,
      availableMicrophones,
      displayStream,
      loopbackStream,
      microphoneStream,
      settings: options.settings,
      notes: [`loopback_device_${error.failure}`],
    });
    stopTracks(loopbackStream);
    stopTracks(microphoneStream);
    throw new PickSourceError(LOOPBACK_FAILURE_CODES[error.failure], error.message, captureReport);
  }

  const captureReport = buildCaptureReportSnapshot({
    mode,
    requestedMicrophoneDeviceId: options.microphoneDeviceId ?? null,
    requestedMicrophoneLabel,
    availableMicrophones,
    displayStream,
    loopbackStream,
    microphoneStream,
    settings: options.settings,
  });

  const sources: PickedCaptureSources = {
    mode,
    displayStream,
    loopbackStream,
    microphoneStream,
    captureReport,
    release: () => {
      stopTracks(sources.displayStream);
      stopTracks(sources.loopbackStream);
      stopTracks(sources.microphoneStream);
    },
  };
  return sources;
};
