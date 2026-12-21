import type { CaptureMode } from "./shared";
import type { CaptureSettings } from "./shared";

export interface CaptureDeviceReport {
  device_id: string;
  label: string;
}

export interface CaptureTrackReport {
  kind: string;
  label: string | null;
  enabled: boolean;
  muted: boolean;
  ready_state: string;
  settings: Record<string, string | number | boolean | null>;
}

export interface CaptureSourceReportSnapshot {
  mode: CaptureMode;
  requested_microphone_device_id: string | null;
  requested_microphone_label: string | null;
  available_microphones: CaptureDeviceReport[];
  /** The loopback input asked for, under Microphone and an audio device (issue #793). */
  requested_loopback_device_id: string | null;
  requested_loopback_label: string | null;
  browser_microphone_track: CaptureTrackReport | null;
  browser_display_audio_track: CaptureTrackReport | null;
  browser_display_video_track: CaptureTrackReport | null;
  browser_loopback_track: CaptureTrackReport | null;
  /** Channel 0 has a source: a share's audio or a loopback input. */
  shared_audio_available: boolean;
  configured_microphone_gain: number;
  configured_system_gain: number;
  configured_echo_cancellation: boolean;
  configured_noise_suppression: boolean;
  configured_auto_gain_control: boolean;
  notes: string[];
}

/** A source a paused page opens again when it resumes. */
export type ReopenedCaptureSource = "microphone" | "audio_device";

/**
 * What a successful resume did to the capture's sources, which the server
 * keeps with the recording (issue #1215). Sources are named, never a device.
 */
export interface CaptureSourceChanges {
  /** Every source was picked afresh, in a new audio context. */
  new_audio_context: boolean;
  /**
   * The sources the page that paused opened again, and whether the browser
   * reports a different device for each (null when it does not say).
   */
  reopened: { source: ReopenedCaptureSource; device_changed: boolean | null }[];
}

export interface CaptureSourceReportPayload
  extends CaptureSourceReportSnapshot {
  attempt_kind: "start" | "resume";
  outcome: "success" | "failure";
  failure_code: string | null;
  failure_message: string | null;
  /** The capture's audio context rate, once a start or resume succeeded. */
  audio_context_sample_rate: number | null;
  /** Null on a start and on a failure. */
  source_changes: CaptureSourceChanges | null;
}

const TRACK_SETTING_KEYS = [
  "deviceId",
  "groupId",
  "displaySurface",
  "channelCount",
  "sampleRate",
  "sampleSize",
  "echoCancellation",
  "noiseSuppression",
  "autoGainControl",
  "latency",
] as const;

const coerceSettingValue = (value: unknown) => {
  if (value == null) {
    return null;
  }
  if (
    typeof value === "string" ||
    typeof value === "number" ||
    typeof value === "boolean"
  ) {
    return value;
  }
  return String(value);
};

export const sanitizeTrackSettings = (
  settings: MediaTrackSettings | undefined,
) => {
  const sanitized: Record<string, string | number | boolean | null> = {};
  if (!settings) {
    return sanitized;
  }

  for (const key of TRACK_SETTING_KEYS) {
    const value = coerceSettingValue(
      settings[key as keyof MediaTrackSettings],
    );
    if (value !== null) {
      sanitized[key] = value;
    }
  }

  return sanitized;
};

export const describeTrack = (
  track: MediaStreamTrack | null | undefined,
): CaptureTrackReport | null => {
  if (!track) {
    return null;
  }

  const settings =
    typeof track.getSettings === "function" ? track.getSettings() : undefined;

  return {
    kind: track.kind,
    label: track.label || null,
    enabled: Boolean(track.enabled),
    muted: Boolean(track.muted),
    ready_state: track.readyState,
    settings: sanitizeTrackSettings(settings),
  };
};

export const listAvailableMicrophones = async (
  mediaDevices?: MediaDevices,
): Promise<CaptureDeviceReport[]> => {
  const resolvedMediaDevices = mediaDevices ?? navigator.mediaDevices;
  if (!resolvedMediaDevices?.enumerateDevices) {
    return [];
  }

  const devices = await resolvedMediaDevices.enumerateDevices();
  return devices
    .filter((device) => device.kind === "audioinput")
    .map((device, index) => ({
      device_id: device.deviceId,
      label: device.label || `Microphone ${index + 1}`,
    }));
};

/**
 * Whether a listing of microphone ids can show that a chosen microphone is gone.
 * Until the page has microphone permission a browser may list placeholders with
 * blank ids (Media Capture and Streams, section 9.2.1: empty strings for
 * deviceId, label and groupId), which prove nothing, so the exact request has to
 * decide instead. A listing with no microphones at all is trusted.
 */
export const isTrustedMicrophoneListing = (deviceIds: readonly string[]) =>
  deviceIds.length === 0 || deviceIds.some((deviceId) => deviceId !== "");

export const buildCaptureSourceReportPayload = (
  snapshot: CaptureSourceReportSnapshot,
  options: {
    attempt_kind: "start" | "resume";
    outcome: "success" | "failure";
    failure_code?: string | null;
    failure_message?: string | null;
    notes?: string[];
    audio_context_sample_rate?: number | null;
    source_changes?: CaptureSourceChanges | null;
  },
): CaptureSourceReportPayload => ({
  ...snapshot,
  notes: [...snapshot.notes, ...(options.notes ?? [])],
  attempt_kind: options.attempt_kind,
  outcome: options.outcome,
  failure_code: options.failure_code ?? null,
  failure_message: options.failure_message ?? null,
  audio_context_sample_rate: options.audio_context_sample_rate ?? null,
  source_changes: options.source_changes ?? null,
});

/** The rate a capture's audio context renders at, when it can be read. */
export const audioContextSampleRate = (
  mixer: { context?: { sampleRate?: number } } | null | undefined,
): number | null => {
  const rate = mixer?.context?.sampleRate;
  return typeof rate === "number" && Number.isFinite(rate) && rate > 0 ? rate : null;
};

const deviceChanged = (
  before: CaptureTrackReport | null,
  after: CaptureTrackReport | null,
): boolean | null => {
  // groupId too: a track opened as "default" keeps that deviceId when the
  // system's default input becomes another device.
  let known = false;
  for (const key of ["deviceId", "groupId"] as const) {
    const was = before?.settings[key];
    const now = after?.settings[key];
    if (typeof was !== "string" || !was || typeof now !== "string" || !now) {
      continue;
    }
    if (was !== now) {
      return true;
    }
    known = true;
  }
  return known ? false : null;
};

/**
 * What a resume in the page that paused opened again, comparing the granted
 * tracks before and after. Only whether a device changed leaves the page.
 */
export const describeReopenedSources = (
  before: CaptureSourceReportSnapshot,
  after: CaptureSourceReportSnapshot,
  reopened: readonly ReopenedCaptureSource[],
): CaptureSourceChanges => ({
  new_audio_context: false,
  reopened: reopened.map((source) => ({
    source,
    device_changed:
      source === "microphone"
        ? deviceChanged(before.browser_microphone_track, after.browser_microphone_track)
        : deviceChanged(before.browser_loopback_track, after.browser_loopback_track),
  })),
});

/** A resume that picked every source afresh, in a new audio context. */
export const SOURCES_PICKED_AFRESH: CaptureSourceChanges = {
  new_audio_context: true,
  reopened: [],
};

export const logCaptureSourceReport = (
  report: CaptureSourceReportPayload,
) => {
  const log =
    report.outcome === "failure" ? console.warn : console.info;
  log("[capture] source report", report);
};

export const describeCaptureSettings = (
  settings: CaptureSettings,
): Pick<
  CaptureSourceReportSnapshot,
  | "configured_microphone_gain"
  | "configured_system_gain"
  | "configured_echo_cancellation"
  | "configured_noise_suppression"
  | "configured_auto_gain_control"
> => ({
  configured_microphone_gain: settings.microphoneGain,
  configured_system_gain: settings.systemGain,
  configured_echo_cancellation: settings.echoCancellation,
  configured_noise_suppression: settings.noiseSuppression,
  configured_auto_gain_control: settings.autoGainControl,
});
