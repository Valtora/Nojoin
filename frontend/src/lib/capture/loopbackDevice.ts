/**
 * The audio device that Microphone and an audio device records on channel 0,
 * the shared-audio channel (issue #793): an input that carries what the
 * computer plays, such as a PipeWire or PulseAudio monitor source, VB-CABLE or
 * Stereo Mix on Windows, or BlackHole on a Mac. To the browser it is an
 * ordinary audio input, opened beside the microphone with getUserMedia, so it
 * works in every desktop browser, Firefox and Safari included.
 */
import type { CaptureMixer } from "./mixer";
import { CaptureResumeSupersededError, type CaptureMode, type CaptureSettings } from "./shared";
import {
  describeTrack,
  isTrustedMicrophoneListing,
  type CaptureDeviceReport,
  type CaptureSourceReportSnapshot,
} from "./sourceReport";

export type LoopbackDeviceFailure =
  | "unset"
  | "unavailable"
  | "same_as_microphone"
  | "opened_as_microphone"
  | "denied"
  | "busy"
  | "mismatch"
  | "failed";

const FAILURE_MESSAGES: Record<LoopbackDeviceFailure, string> = {
  unset:
    "No audio device is chosen. Choose the one that carries the meeting's sound in Settings > Recording.",
  unavailable:
    "The audio device chosen in Settings > Recording is not available. Connect it or choose another, then try again.",
  same_as_microphone:
    "The audio device and the microphone are the same input. Choose an audio device that carries the meeting's sound in Settings > Recording.",
  opened_as_microphone:
    "The microphone opened the same input as the audio device, so both channels would record the meeting's sound. Choose your microphone in Settings > Recording rather than System default, or set the computer's default input back to it.",
  denied:
    "Permission to record the audio device was denied. Allow microphone access for Nojoin in your browser, then try again.",
  busy:
    "The audio device is busy or could not start. Close other applications using it, then try again.",
  mismatch:
    "The browser opened a different input from the audio device chosen in Settings > Recording, so Nojoin did not record it. Check the device, then try again.",
  failed:
    "Nojoin could not open the audio device. Check it in Settings > Recording, then try again.",
};

/** The loopback input could not be opened; `failure` says why. */
export class LoopbackDeviceError extends Error {
  readonly failure: LoopbackDeviceFailure;

  constructor(failure: LoopbackDeviceFailure, options?: ErrorOptions) {
    super(FAILURE_MESSAGES[failure], options);
    this.name = "LoopbackDeviceError";
    this.failure = failure;
    Object.setPrototypeOf(this, LoopbackDeviceError.prototype);
  }
}

const errorName = (error: unknown) =>
  error && typeof error === "object" && "name" in error ? String(error.name) : "";

const failureOf = (error: unknown): LoopbackDeviceFailure => {
  const name = errorName(error);
  if (name === "NotFoundError" || name === "OverconstrainedError" || name === "DevicesNotFoundError") {
    return "unavailable";
  }
  if (name === "NotAllowedError" || name === "PermissionDeniedError" || name === "SecurityError") {
    return "denied";
  }
  if (name === "NotReadableError" || name === "TrackStartError" || name === "AbortError") {
    return "busy";
  }
  return "failed";
};

/**
 * A loopback input opens with the browser's voice processing off: echo
 * cancellation would remove the far side of the meeting, which is what it
 * carries, and noise suppression and auto gain would only distort it.
 */
export const loopbackAudioConstraints = (deviceId: string): MediaTrackConstraints => ({
  deviceId: { exact: deviceId },
  echoCancellation: false,
  noiseSuppression: false,
  autoGainControl: false,
});

const stopStream = (stream: MediaStream) => stream.getTracks().forEach((track) => track.stop());

/**
 * Opens exactly the chosen loopback input. Unlike the microphone it never
 * falls back to the default input, which would record the room on both
 * channels. A trusted listing (`isTrustedMicrophoneListing`) without the
 * device refuses it before asking; blank placeholder ids, before the page has
 * microphone permission (#792), leave the decision to the exact request.
 */
export const openLoopbackDevice = async (options: {
  deviceId: string | null;
  microphoneDeviceId: string | null;
  mediaDevices: MediaDevices;
  inputs?: readonly CaptureDeviceReport[];
}): Promise<MediaStream> => {
  const { deviceId } = options;
  if (!deviceId) {
    throw new LoopbackDeviceError("unset");
  }
  // Chromium opens its "default" input for a microphone left at System default.
  if (deviceId === (options.microphoneDeviceId ?? "default")) {
    throw new LoopbackDeviceError("same_as_microphone");
  }
  const listedIds = (options.inputs ?? []).map((device) => device.device_id);
  if (listedIds.length > 0 && isTrustedMicrophoneListing(listedIds) && !listedIds.includes(deviceId)) {
    throw new LoopbackDeviceError("unavailable");
  }

  let stream: MediaStream;
  try {
    stream = await options.mediaDevices.getUserMedia({ audio: loopbackAudioConstraints(deviceId) });
  } catch (error: unknown) {
    throw new LoopbackDeviceError(failureOf(error), { cause: error });
  }

  const track = stream.getAudioTracks()[0];
  if (!track || track.readyState !== "live") {
    stopStream(stream);
    throw new LoopbackDeviceError("unavailable");
  }
  const grantedId = typeof track.getSettings === "function" ? track.getSettings().deviceId : undefined;
  if (grantedId && grantedId !== deviceId) {
    stopStream(stream);
    throw new LoopbackDeviceError("mismatch");
  }
  return stream;
};

const grantedDeviceId = (stream: MediaStream | null | undefined) => {
  const track = stream?.getAudioTracks()[0];
  if (!track || track.readyState !== "live" || typeof track.getSettings !== "function") {
    return null;
  }
  return track.getSettings().deviceId || null;
};

/**
 * Refuses a microphone that opened the audio device's own input, which would
 * record the meeting on both channels and the user on neither. Firefox and
 * Safari report the input a request actually opened, so this catches a
 * microphone left at System default while the computer's default input is the
 * audio device, which no listing can show before both open. Chromium reports
 * its "default" alias instead, which `openLoopbackDevice` refuses up front.
 * Different ids never match, so nothing else is refused.
 */
export const assertSeparateInputs = (
  microphoneStream: MediaStream | null | undefined,
  loopbackStream: MediaStream | null | undefined,
) => {
  const microphoneId = grantedDeviceId(microphoneStream);
  if (microphoneId && microphoneId === grantedDeviceId(loopbackStream)) {
    throw new LoopbackDeviceError("opened_as_microphone");
  }
};

/** Whether a capture records an audio device whose input has ended, unplugged or taken by the system. */
export const loopbackDeviceEnded = (sources: {
  mode: CaptureMode;
  loopbackStream: MediaStream | null;
}) =>
  sources.mode === "loopback_device" &&
  !(sources.loopbackStream?.getAudioTracks().some((track) => track.readyState === "live") ?? false);

export interface LoopbackRuntime {
  sources: { mode: CaptureMode; loopbackStream: MediaStream | null; microphoneStream?: MediaStream | null };
  mixer: Pick<CaptureMixer, "replaceSharedAudio">;
  captureReport: CaptureSourceReportSnapshot;
}

const REOPENED_NOTE = "reopened_loopback_device_after_pause";

/**
 * Opens the audio device chosen in Settings again, after the one a paused
 * capture recorded from ended, and attaches it to the existing capture graph.
 * Adopted only while the same paused capture still owns this Resume.
 */
export const reconnectLoopbackDevice = async (
  runtime: LoopbackRuntime,
  settings: CaptureSettings,
  isCurrent: () => boolean,
  mediaDevices: MediaDevices = navigator.mediaDevices,
): Promise<void> => {
  let inputs: CaptureDeviceReport[] = [];
  try {
    inputs = (await mediaDevices.enumerateDevices())
      .filter((device) => device.kind === "audioinput")
      .map((device) => ({ device_id: device.deviceId, label: device.label }));
  } catch {
    // The exact request decides instead.
  }
  const stream = await openLoopbackDevice({
    deviceId: settings.loopbackDeviceId,
    microphoneDeviceId: settings.microphoneDeviceId,
    mediaDevices,
    inputs,
  });
  try {
    // A Stop or Discard during the permission prompt must not leave it live.
    if (!isCurrent()) {
      throw new CaptureResumeSupersededError();
    }
    assertSeparateInputs(runtime.sources.microphoneStream, stream);
    runtime.mixer.replaceSharedAudio(stream);
  } catch (error) {
    stopStream(stream);
    throw error;
  }
  if (runtime.sources.loopbackStream) {
    stopStream(runtime.sources.loopbackStream);
  }
  runtime.sources.loopbackStream = stream;
  runtime.captureReport = {
    ...runtime.captureReport,
    requested_loopback_device_id: settings.loopbackDeviceId,
    requested_loopback_label:
      inputs.find((device) => device.device_id === settings.loopbackDeviceId)?.label || null,
    browser_loopback_track: describeTrack(stream.getAudioTracks()[0]),
    shared_audio_available: true,
    notes: [...runtime.captureReport.notes.filter((note) => note !== REOPENED_NOTE), REOPENED_NOTE],
  };
};
