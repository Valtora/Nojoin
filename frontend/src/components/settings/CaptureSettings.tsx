"use client";

import { ButtonBase, InputBase, SelectBase } from "@/components/ui/nativeBases";
import { useCallback, useEffect, useRef, useState } from "react";
import { Loader2, Mic, RefreshCw } from "lucide-react";

import { startAudioContext } from "@/lib/capture/audioStart";
import { useCapture } from "@/lib/capture/CaptureProvider";
import {
  AudioNotStartedError,
  effectiveCaptureMode,
  recordingSourceOptions,
  type CaptureSettings as CaptureSettingsValues,
  type CaptureStartMode,
} from "@/lib/capture/shared";
import { getErrorMessage } from "@/lib/errors";

import SettingsBlock from "./SettingsBlock";
import SettingsCallout from "./SettingsCallout";
import SettingsCard from "./SettingsCard";
import SettingsRow from "./SettingsRow";
import {
  SETTINGS_BUTTON_SECONDARY,
  SETTINGS_CONTROL_END,
  SETTINGS_SELECT_CLASS,
  SETTINGS_VALUE_CLASS,
} from "./settingsControls";
import { Switch } from "@/components/ui/Switch";

interface MicrophoneOption {
  deviceId: string;
  /** The browser's own name for the input, blank where it has not named its inputs. */
  label: string;
}

/** A listing to show, or `microphones: null` to keep the one shown, with any error to report. */
interface MicrophoneListing {
  microphones: MicrophoneOption[] | null;
  error: string | null;
}

const ENUMERATION_UNAVAILABLE_MESSAGE =
  "This browser cannot enumerate microphone devices yet. Grant microphone permission, then refresh the list.";

const ACCESS_DENIED_MESSAGE =
  "This browser lists its inputs by name only once Nojoin may use the microphone, and that was not allowed. Allow the microphone for this site from the browser's address bar, then select Refresh devices again.";

/** Beside a saved name shown while the browser has not named its inputs (issue #1167). */
const SAVED_NAME_NOTE =
  "Until then a saved choice shows the name it had when you chose it, whether or not it is connected now.";

/** The browser's audio inputs as it lists them, blank placeholders included. */
const listMicrophones = async (mediaDevices: MediaDevices): Promise<MicrophoneOption[]> =>
  (await mediaDevices.enumerateDevices())
    .filter((device) => device.kind === "audioinput")
    .map((device) => ({ deviceId: device.deviceId, label: device.label }));

/**
 * Whether a listing names every input it lists, by id and by label. Until the
 * page may use the microphone, browsers list a blank placeholder instead (Media
 * Capture and Streams, section 9.2.1). Chromium and Safari name the inputs once
 * microphone permission is granted; Firefox only after a microphone request has
 * succeeded in this page, and then until the page is left, whatever permission
 * it keeps (issue #1163). Firefox's legacy listing, which it still gives a few
 * sites or a changed preference, has real ids with blank labels until then, so
 * an id alone is not a name (issue #1167). A listing with no inputs hides none.
 */
const namesInputs = (microphones: readonly MicrophoneOption[]) =>
  microphones.every((device) => device.deviceId !== "" && device.label !== "");

/** What a select shows for an input: its name, or a numbered stand-in where the browser gave none. */
const inputName = (device: MicrophoneOption, index: number) => device.label || `Microphone ${index + 1}`;

/**
 * What Refresh devices opens so the browser names its inputs: the chosen
 * microphone, as Start and the input test open it, or else the default input.
 * Asked for as an ideal, a chosen microphone that has gone opens the default
 * rather than failing the listing (issue #1167).
 */
const accessRequest = (microphoneDeviceId: string | null): MediaStreamConstraints => ({
  audio: microphoneDeviceId ? { deviceId: microphoneDeviceId } : true,
});

/** Lists the inputs while a microphone request holds the page's access, then stops it. */
const listMicrophonesWithAccess = async (mediaDevices: MediaDevices, request: MediaStreamConstraints) => {
  const stream = await mediaDevices.getUserMedia(request);
  try {
    return await listMicrophones(mediaDevices);
  } finally {
    stream.getTracks().forEach((track) => track.stop());
  }
};

const describeAccessFailure = (error: unknown) => {
  const name = error && typeof error === "object" && "name" in error ? String(error.name) : "";
  if (name === "NotAllowedError" || name === "PermissionDeniedError" || name === "SecurityError") {
    return ACCESS_DENIED_MESSAGE;
  }
  return `Nojoin could not open the microphone to list this browser's inputs: ${getErrorMessage(
    error,
    "the browser gave no reason",
  )}. Select Refresh devices to try again.`;
};

/**
 * Lists the inputs. With an `access` request, a listing that does not name
 * them opens the microphone for a moment so the browser does, which may ask for
 * permission. So does an empty one, so a browser with no input says so rather
 * than showing an empty list. Never rejects: a failure comes back as the
 * listing's error.
 */
const readMicrophones = async (
  mediaDevices: MediaDevices,
  access: MediaStreamConstraints | null,
): Promise<MicrophoneListing> => {
  let microphones: MicrophoneOption[];
  try {
    microphones = await listMicrophones(mediaDevices);
  } catch (error: unknown) {
    return { microphones: null, error: getErrorMessage(error, "Failed to refresh microphone devices.") };
  }
  if (!access || (microphones.length > 0 && namesInputs(microphones)) || !mediaDevices.getUserMedia) {
    return { microphones, error: null };
  }
  try {
    return { microphones: await listMicrophonesWithAccess(mediaDevices, access), error: null };
  } catch (error: unknown) {
    return { microphones, error: describeAccessFailure(error) };
  }
};

/**
 * The listing to show once another arrives. The latest one asked for wins,
 * except that placeholders never replace a listing that names the inputs, and
 * one that names them replaces placeholders even when a later listing was
 * asked for meanwhile, such as a devicechange during Refresh devices (#1167).
 */
const nextShownListing = (
  shown: MicrophoneOption[] | null,
  next: MicrophoneOption[],
  latest: boolean,
) => {
  const shownNamed = shown !== null && namesInputs(shown);
  if (namesInputs(next)) {
    return latest || !shownNamed ? next : shown;
  }
  return latest && !shownNamed ? next : shown;
};

/**
 * Whether a saved input the listing does not include is not connected. Only a
 * listing that names its inputs can show that. Placeholders, no listing yet and
 * a saved name prove nothing either way.
 */
const showsMissingAsUnplugged = (microphones: readonly MicrophoneOption[] | null) =>
  microphones !== null && microphones.length > 0 && namesInputs(microphones);

/**
 * What a select shows for a saved input the listing does not include, so the
 * choice stays selected: the name saved with it, where there is one.
 */
const savedInputLabel = (
  noun: string,
  savedLabel: string | null,
  microphones: readonly MicrophoneOption[] | null,
) => {
  const name = savedLabel ?? `Chosen ${noun}`;
  return showsMissingAsUnplugged(microphones) ? `${name} (not connected)` : name;
};

/** The browser's name for an input it lists, for saving with the choice; never a stand-in. */
const listedLabel = (microphones: readonly MicrophoneOption[] | null, deviceId: string | null) =>
  (deviceId && microphones?.find((device) => device.deviceId === deviceId)?.label) || null;

/** Recording source's choices (#958, #793); `recordingSourceOptions` orders them per browser. */
const RECORDING_SOURCE_LABELS: Record<CaptureStartMode, string> = {
  shared_audio: "Microphone and system audio",
  loopback_device: "Microphone and an audio device",
  microphone_only: "Microphone only",
  ask: "Ask each time",
};

/** Before detection settles, and in a browser that cannot record, the select keeps its long-standing choices. */
const UNDETECTED_SOURCE_OPTIONS: CaptureStartMode[] = ["shared_audio", "microphone_only", "ask"];

const GAIN_MIN = 0;
const GAIN_MAX = 3;
const GAIN_STEP = 0.05;

const clampPreviewLevel = (value: number) =>
  Math.max(0, Math.min(100, Math.round(value)));

const formatGainLabel = (value: number) => `${value.toFixed(2)}x`;

/** The input test's words when the browser does not start audio (issue #925). */
const PREVIEW_AUDIO_NOT_STARTED_MESSAGE =
  "The browser did not start audio, so the input test stopped and released the microphone. Select Start input test to try again. If it keeps happening, check that this device can play sound, or use another browser.";

/** The microphone and shared-audio sliders are identical but for their value. */
const GainSlider = ({
  value,
  onChange,
  label,
}: {
  value: number;
  onChange: (value: number) => void;
  label: string;
}) => (
  <div className="space-y-2">
    <InputBase
      type="range"
      aria-label={label}
      min={GAIN_MIN}
      max={GAIN_MAX}
      step={GAIN_STEP}
      value={value}
      onChange={(event) => onChange(Number(event.target.value))}
      className="w-full accent-action"
    />
    <div className="flex items-center justify-between text-xs contrast-helper">
      <span>Quieter</span>
      <span className="font-semibold text-contrast-muted">
        {formatGainLabel(value)}
      </span>
      <span>Louder</span>
    </div>
  </div>
);

const MeterBar = ({
  label,
  value,
  tone,
}: {
  label: string;
  value: number;
  tone: "orange" | "emerald";
}) => {
  const backgroundClass =
    tone === "orange"
      ? "bg-action"
      : "bg-status-success-fg";

  return (
    <div className="space-y-2">
      <div className="flex items-center justify-between text-xs font-semibold uppercase tracking-[0.18em] text-contrast-helper">
        <span>{label}</span>
        <span>{value}%</span>
      </div>
      {/* The meter sits in an inset block, so the inset fill would vanish. */}
      <div className="h-3 overflow-hidden rounded-full bg-surface-border">
        <div
          className={`h-full rounded-full transition-[width] duration-75 ${backgroundClass}`}
          style={{ width: `${value}%` }}
        />
      </div>
    </div>
  );
};

/**
 * The audio device Microphone and an audio device records as the meeting's
 * audio (issue #793): an input that carries what the computer plays. It is
 * chosen from the same inputs as the microphone, but never falls back to the
 * default one, so a device that is not listed now stays chosen and is named
 * as such rather than replaced.
 */
const AudioDeviceRow = ({
  microphones,
  loopbackDeviceId,
  loopbackDeviceLabel,
  microphoneDeviceId,
  onChange,
}: {
  microphones: MicrophoneOption[] | null;
  loopbackDeviceId: string | null;
  loopbackDeviceLabel: string | null;
  microphoneDeviceId: string | null;
  onChange: (loopbackDeviceId: string | null) => void;
}) => {
  // Until the page may use the microphone, browsers list blank placeholders (#792, #1163).
  const named = microphones === null || namesInputs(microphones);
  const choosable = (microphones ?? []).filter((device) => device.deviceId !== "");
  const missing =
    Boolean(loopbackDeviceId) && !choosable.some((device) => device.deviceId === loopbackDeviceId);
  const sameAsMicrophone =
    Boolean(loopbackDeviceId) && loopbackDeviceId === (microphoneDeviceId ?? "default");
  const description = [
    "Recorded as the meeting's audio with Microphone and an audio device. Choose an input that carries what this computer plays: Monitor of your speakers on Linux, CABLE Output or Stereo Mix on Windows, or BlackHole on a Mac.",
    named
      ? null
      : "The browser lists its inputs only once Nojoin may use the microphone: select Refresh devices and allow it.",
    !named && missing && loopbackDeviceLabel ? SAVED_NAME_NOTE : null,
    // A long name can clip "(not connected)" off the select on a narrow screen.
    missing && showsMissingAsUnplugged(microphones) ? "The chosen device is not connected." : null,
    sameAsMicrophone ? "This is the microphone's input too, so Start will refuse it." : null,
  ].filter(Boolean).join(" ");

  return (
    <SettingsRow
      id="recording-audio-device"
      label="Audio device"
      controlId="recording-audio-device-select"
      description={description}
    >
      <SelectBase
        id="recording-audio-device-select"
        aria-describedby="recording-audio-device-select-help"
        data-ui-fill="control"
        data-ui-disabled-fill="control-disabled"
        data-ui-border="full"
        value={loopbackDeviceId ?? ""}
        onChange={(event) => onChange(event.target.value || null)}
        className={SETTINGS_SELECT_CLASS}
      >
        <option value="">None</option>
        {missing ? (
          <option value={loopbackDeviceId!}>
            {savedInputLabel("device", loopbackDeviceLabel, microphones)}
          </option>
        ) : null}
        {choosable.map((device, index) => (
          <option key={device.deviceId} value={device.deviceId}>
            {inputName(device, index)}
          </option>
        ))}
      </SelectBase>
    </SettingsRow>
  );
};

/**
 * Microphone selection and levels. The browser processing toggles and the
 * quiet-audio reminders are in CaptureProcessingSettings, behind the Advanced
 * gate.
 */
export default function CaptureSettings() {
  const { settings, support, updateSettings } = useCapture();
  const microphoneOnly = support.supported && support.mode === "microphone_only";
  const sourceOptions = support.supported ? recordingSourceOptions(support) : UNDETECTED_SOURCE_OPTIONS;
  const sourceValue = support.supported
    ? effectiveCaptureMode(support, settings.startMode)
    : settings.startMode;
  // A desktop browser records an audio device beside the microphone (issue #793).
  const audioDevice = support.supported && Boolean(support.loopbackDevice);
  // Null until the first listing arrives.
  const [microphones, setMicrophones] = useState<MicrophoneOption[] | null>(null);
  const [loadingDevices, setLoadingDevices] = useState(false);
  const [deviceError, setDeviceError] = useState<string | null>(null);
  // Listings can overlap (the first, devicechange, Refresh devices, the input
  // test); `nextShownListing` picks which one is shown.
  const listingRequestRef = useRef(0);
  const [previewEnabled, setPreviewEnabled] = useState(false);
  const [previewLevel, setPreviewLevel] = useState(0);
  const [previewRawLevel, setPreviewRawLevel] = useState(0);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const previewGainRef = useRef<GainNode | null>(null);
  const previewAnalyserRef = useRef<AnalyserNode | null>(null);
  const previewRawAnalyserRef = useRef<AnalyserNode | null>(null);
  const previewFrameRef = useRef<number | null>(null);

  /** Shows a listing where `nextShownListing` prefers it, and its error if it is the latest. */
  const showListing = useCallback((request: number, listing: MicrophoneListing) => {
    const latest = request === listingRequestRef.current;
    const next = listing.microphones;
    if (next) {
      setMicrophones((shown) => nextShownListing(shown, next, latest));
    }
    if (latest) {
      setDeviceError(listing.error);
    }
  }, []);

  /** Lists the inputs again, as they are now, without asking for anything. */
  const relistMicrophones = useCallback(
    (mediaDevices: MediaDevices) => {
      const request = ++listingRequestRef.current;
      return readMicrophones(mediaDevices, null).then((listing) => showListing(request, listing));
    },
    [showListing],
  );

  // Keeps the browser's names for the saved inputs with them, so a later visit
  // shows them before the browser names its inputs again (issue #1167). Only a
  // listing that names its inputs supplies a name, never a stand-in.
  useEffect(() => {
    if (!microphones || !namesInputs(microphones)) {
      return;
    }
    const patch: Partial<CaptureSettingsValues> = {};
    const microphoneLabel = listedLabel(microphones, settings.microphoneDeviceId);
    if (microphoneLabel && microphoneLabel !== settings.microphoneDeviceLabel) {
      patch.microphoneDeviceLabel = microphoneLabel;
    }
    const loopbackLabel = listedLabel(microphones, settings.loopbackDeviceId);
    if (loopbackLabel && loopbackLabel !== settings.loopbackDeviceLabel) {
      patch.loopbackDeviceLabel = loopbackLabel;
    }
    if (Object.keys(patch).length > 0) {
      updateSettings(patch);
    }
  }, [
    microphones,
    settings.loopbackDeviceId,
    settings.loopbackDeviceLabel,
    settings.microphoneDeviceId,
    settings.microphoneDeviceLabel,
    updateSettings,
  ]);

  useEffect(() => {
    const mediaDevices = navigator.mediaDevices;
    if (!mediaDevices?.enumerateDevices) {
      setDeviceError(ENUMERATION_UNAVAILABLE_MESSAGE);
      return;
    }

    void relistMicrophones(mediaDevices);
    const handleDeviceChange = () => {
      void relistMicrophones(mediaDevices);
    };
    mediaDevices.addEventListener?.("devicechange", handleDeviceChange);

    return () => {
      // A listing still running after this is no longer the latest.
      listingRequestRef.current += 1;
      mediaDevices.removeEventListener?.("devicechange", handleDeviceChange);
    };
  }, [relistMicrophones]);

  useEffect(() => {
    if (!previewGainRef.current) {
      return;
    }
    previewGainRef.current.gain.value = settings.microphoneGain;
  }, [settings.microphoneGain]);

  useEffect(() => {
    if (!previewEnabled) {
      return;
    }

    if (!navigator.mediaDevices?.getUserMedia) {
      setPreviewError(
        "This browser cannot open a microphone preview. Use a current version of Chrome, Edge, Firefox or Safari.",
      );
      setPreviewEnabled(false);
      return;
    }

    let cancelled = false;
    // This run's microphone and audio context from the moment each opens, so
    // its cleanup releases them even while the browser is still starting
    // audio (issue #925).
    let localStream: MediaStream | null = null;
    let localContext: AudioContext | null = null;

    const stopPreview = () => {
      if (previewFrameRef.current !== null) {
        cancelAnimationFrame(previewFrameRef.current);
        previewFrameRef.current = null;
      }
      previewGainRef.current = null;
      previewAnalyserRef.current = null;
      previewRawAnalyserRef.current = null;
      localStream?.getTracks().forEach((track) => track.stop());
      localStream = null;
      void localContext?.close().catch(() => {});
      localContext = null;
      setPreviewLevel(0);
      setPreviewRawLevel(0);
    };

    const startPreview = async () => {
      setPreviewLoading(true);
      setPreviewError(null);

      try {
        const stream = await navigator.mediaDevices.getUserMedia({
          audio: {
            deviceId: settings.microphoneDeviceId
              ? { exact: settings.microphoneDeviceId }
              : undefined,
            echoCancellation: settings.echoCancellation,
            noiseSuppression: settings.noiseSuppression,
            autoGainControl: settings.autoGainControl,
          },
        });

        if (cancelled) {
          stream.getTracks().forEach((track) => track.stop());
          return;
        }
        localStream = stream;
        // With the microphone open, every browser names its inputs (#1163).
        if (typeof navigator.mediaDevices.enumerateDevices === "function") {
          void relistMicrophones(navigator.mediaDevices);
        }

        const context = new AudioContext();
        localContext = context;
        await startAudioContext(context);
        if (cancelled) {
          return;
        }

        const source = context.createMediaStreamSource(stream);
        const gainNode = context.createGain();
        gainNode.gain.value = settings.microphoneGain;
        const rawAnalyser = context.createAnalyser();
        const analyser = context.createAnalyser();
        rawAnalyser.fftSize = 256;
        analyser.fftSize = 256;
        rawAnalyser.smoothingTimeConstant = 0.8;
        analyser.smoothingTimeConstant = 0.8;

        source.connect(rawAnalyser);
        source.connect(gainNode);
        gainNode.connect(analyser);

        previewGainRef.current = gainNode;
        previewAnalyserRef.current = analyser;
        previewRawAnalyserRef.current = rawAnalyser;

        const readLevel = (target: AnalyserNode) => {
          const samples = new Uint8Array(target.fftSize);
          target.getByteTimeDomainData(samples);
          let sumSquares = 0;
          for (const sample of samples) {
            const centered = (sample - 128) / 128;
            sumSquares += centered * centered;
          }
          return clampPreviewLevel(Math.sqrt(sumSquares / samples.length) * 180);
        };

        const tick = () => {
          if (cancelled || !previewAnalyserRef.current || !previewRawAnalyserRef.current) {
            return;
          }
          setPreviewRawLevel(readLevel(previewRawAnalyserRef.current));
          setPreviewLevel(readLevel(previewAnalyserRef.current));
          previewFrameRef.current = requestAnimationFrame(tick);
        };

        previewFrameRef.current = requestAnimationFrame(tick);
      } catch (error) {
        if (!cancelled) {
          stopPreview();
          setPreviewError(
            error instanceof AudioNotStartedError
              ? PREVIEW_AUDIO_NOT_STARTED_MESSAGE
              : getErrorMessage(error, "Failed to start the microphone input test."),
          );
          setPreviewEnabled(false);
        }
      } finally {
        if (!cancelled) {
          setPreviewLoading(false);
        }
      }
    };

    void startPreview();

    return () => {
      cancelled = true;
      stopPreview();
    };
  }, [
    previewEnabled,
    relistMicrophones,
    settings.autoGainControl,
    settings.echoCancellation,
    settings.microphoneGain,
    settings.microphoneDeviceId,
    settings.noiseSuppression,
  ]);

  // Turning the test off while it starts leaves previewLoading set, since only
  // the current run clears it, so the spinner also needs the test on.
  const previewStarting = previewEnabled && previewLoading;

  // Refresh devices asks for the microphone when the browser has not named its
  // inputs, so they can be chosen in Firefox and Safari, and in Chromium before
  // permission, without knowing to run the input test first.
  const refreshDevices = async () => {
    const mediaDevices = navigator.mediaDevices;
    if (!mediaDevices?.enumerateDevices) {
      setDeviceError(ENUMERATION_UNAVAILABLE_MESSAGE);
      return;
    }

    const request = ++listingRequestRef.current;
    setLoadingDevices(true);
    try {
      showListing(request, await readMicrophones(mediaDevices, accessRequest(settings.microphoneDeviceId)));
    } finally {
      setLoadingDevices(false);
    }
  };

  // Before the first listing, nothing is known to be unnamed.
  const namedInputs = microphones === null || namesInputs(microphones);
  const choosableMicrophones = (microphones ?? []).filter((device) => device.deviceId !== "");
  const savedMicrophoneMissing =
    Boolean(settings.microphoneDeviceId) &&
    !choosableMicrophones.some((device) => device.deviceId === settings.microphoneDeviceId);

  return (
    <SettingsCard
      id="recording-input"
      title="Input"
      description={
        microphoneOnly && !audioDevice
          ? "The microphone used for recording. This browser records it without shared audio. Nojoin balances levels while recording."
          : microphoneOnly
            ? "The microphone used for recording, on its own or alongside an audio device. Nojoin balances levels while recording."
            : "The microphone used for recording, on its own or alongside shared audio. Nojoin balances levels while recording."
      }
      headerAside={
        <ButtonBase
          data-ui-fill="card"
          data-ui-hover="inset"
          data-ui-active="inset"
          data-ui-border="full"
          chrome="action"
          type="button"
          onClick={() => void refreshDevices()}
          disabled={loadingDevices}
          className={SETTINGS_BUTTON_SECONDARY}
        >
          {loadingDevices ? (
            <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
          ) : (
            <RefreshCw className="h-4 w-4" aria-hidden="true" />
          )}
          Refresh devices
        </ButtonBase>
      }
    >
      {deviceError ? (
        <SettingsBlock>
          <SettingsCallout tone="warning" title="Microphone list unavailable">
            <p className="leading-6">{deviceError}</p>
          </SettingsCallout>
        </SettingsBlock>
      ) : null}

      {/* A browser with one source is told so rather than offered a choice
          that would do nothing. */}
      {sourceOptions.length === 1 ? (
        <SettingsRow
          id="recording-source"
          label="Recording source"
          description="This browser can't share system audio, so Start Meeting records your microphone only."
          controlClassName={SETTINGS_CONTROL_END}
        >
          <p className={SETTINGS_VALUE_CLASS}>Microphone only</p>
        </SettingsRow>
      ) : (
        <SettingsRow
          id="recording-source"
          label="Recording source"
          controlId="recording-source-select"
          description={
            microphoneOnly
              ? "What Start Meeting records in this browser, which can't share system audio. Microphone and an audio device also records the audio device below, which can carry a meeting app's sound."
              : audioDevice
                ? "What Start Meeting records in this browser. Microphone and system audio opens the browser's share picker; Microphone and an audio device records the audio device below instead; Ask each time lets you choose at every Start."
                : "What Start Meeting records in this browser. Microphone and system audio opens the browser's share picker; Ask each time lets you choose at every Start."
          }
        >
          <SelectBase
            id="recording-source-select"
            aria-describedby="recording-source-select-help"
            data-ui-fill="control"
            data-ui-disabled-fill="control-disabled"
            data-ui-border="full"
            value={sourceValue}
            onChange={(event) =>
              updateSettings({ startMode: event.target.value as CaptureStartMode })
            }
            className={SETTINGS_SELECT_CLASS}
          >
            {sourceOptions.map((value) => (
              <option key={value} value={value}>
                {RECORDING_SOURCE_LABELS[value]}
              </option>
            ))}
          </SelectBase>
        </SettingsRow>
      )}

      <SettingsRow
        id="recording-microphone"
        label="Microphone"
        controlId="recording-microphone-select"
        description={[
          microphoneOnly
            ? audioDevice
              ? "Recorded on its own, or with the audio device below, as Recording source sets."
              : "Recorded on its own: this browser cannot share system audio."
            : audioDevice
              ? "Recorded with system audio or the audio device below, or on its own, as Recording source sets."
              : "Recorded with system audio, or on its own, as Recording source sets.",
          namedInputs
            ? null
            : "Select Refresh devices and allow the microphone to list this browser's inputs by name.",
          !namedInputs && savedMicrophoneMissing && settings.microphoneDeviceLabel ? SAVED_NAME_NOTE : null,
          savedMicrophoneMissing && showsMissingAsUnplugged(microphones)
            ? "The chosen microphone is not connected."
            : null,
        ].filter(Boolean).join(" ")}
      >
        <SelectBase
          id="recording-microphone-select"
          aria-describedby="recording-microphone-select-help"
          data-ui-fill="control"
          data-ui-disabled-fill="control-disabled"
          data-ui-border="full"
          value={settings.microphoneDeviceId || ""}
          onChange={(event) => {
            const microphoneDeviceId = event.target.value || null;
            updateSettings({
              microphoneDeviceId,
              microphoneDeviceLabel: listedLabel(microphones, microphoneDeviceId),
            });
          }}
          className={SETTINGS_SELECT_CLASS}
        >
          <option value="">System default</option>
          {/* A saved microphone the listing does not show stays selected. */}
          {savedMicrophoneMissing ? (
            <option value={settings.microphoneDeviceId!}>
              {savedInputLabel("microphone", settings.microphoneDeviceLabel, microphones)}
            </option>
          ) : null}
          {/* A blank placeholder id would read as System default, so choosing it would save nothing. */}
          {choosableMicrophones.map((device, index) => (
            <option key={device.deviceId} value={device.deviceId}>
              {inputName(device, index)}
            </option>
          ))}
        </SelectBase>
      </SettingsRow>

      {audioDevice ? (
        <AudioDeviceRow
          microphones={microphones}
          loopbackDeviceId={settings.loopbackDeviceId}
          loopbackDeviceLabel={settings.loopbackDeviceLabel}
          microphoneDeviceId={settings.microphoneDeviceId}
          onChange={(loopbackDeviceId) =>
            updateSettings({ loopbackDeviceId, loopbackDeviceLabel: listedLabel(microphones, loopbackDeviceId) })
          }
        />
      ) : null}

      <SettingsRow
        id="recording-release-microphone-on-pause"
        labelId="recording-release-microphone-on-pause-label"
        descriptionId="recording-release-microphone-on-pause-help"
        label="Release the microphone while paused"
        description="In this browser, free the microphone after Pause so another application can use it. Shared audio and any audio device stay open. Resume opens the microphone again and may ask for permission."
        controlClassName={SETTINGS_CONTROL_END}
      >
        <Switch
          aria-labelledby="recording-release-microphone-on-pause-label"
          aria-describedby="recording-release-microphone-on-pause-help"
          checked={settings.releaseMicrophoneOnPause}
          onCheckedChange={(releaseMicrophoneOnPause) => updateSettings({ releaseMicrophoneOnPause })}
        />
      </SettingsRow>

      <SettingsRow
        id="recording-microphone-gain"
        label="Microphone gain"
        description="The local microphone level mixed into the recording."
      >
        <GainSlider
          value={settings.microphoneGain}
          onChange={(microphoneGain) => updateSettings({ microphoneGain })}
          label="Microphone gain"
        />
      </SettingsRow>

      <SettingsRow
        id="recording-shared-audio-gain"
        label="Shared-audio gain"
        description="The shared tab, system audio or audio device level, relative to your microphone."
      >
        <GainSlider
          value={settings.systemGain}
          onChange={(systemGain) => updateSettings({ systemGain })}
          label="Shared-audio gain"
        />
      </SettingsRow>

      <SettingsRow
        id="recording-automatic-levels"
        label="Automatic levels"
        description="Nojoin balances the sources while recording, starting from the mix the sliders above set."
        controlClassName={SETTINGS_CONTROL_END}
      >
        <p className={SETTINGS_VALUE_CLASS}>Always on</p>
      </SettingsRow>

      <SettingsBlock
        id="recording-input-test"
        label="Live microphone input test"
        description="Preview your microphone locally and raise the gain until speech lands comfortably in the meter. Shared-audio gain is best checked during a short test recording."
        aside={
          <ButtonBase
            data-ui-fill="card"
            data-ui-hover="inset"
            data-ui-active="inset"
            data-ui-border="full"
            chrome="action"
            type="button"
            // Not a loading button: Stop input test also cancels a start the
            // browser is slow to finish.
            aria-busy={previewStarting || undefined}
            onClick={() => {
              setPreviewError(null);
              setPreviewEnabled((current) => !current);
            }}
            className={SETTINGS_BUTTON_SECONDARY}
          >
            {previewStarting ? (
              <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
            ) : (
              <Mic className="h-4 w-4" aria-hidden="true" />
            )}
            {previewEnabled ? "Stop input test" : "Start input test"}
          </ButtonBase>
        }
        inset
        contentClassName="space-y-4"
      >
        <div className="grid gap-4 @min-[35rem]:grid-cols-2">
          <MeterBar label="Raw microphone" value={previewRawLevel} tone="emerald" />
          <MeterBar
            label="After microphone gain"
            value={previewLevel}
            tone="orange"
          />
        </div>

        {previewError ? (
          <SettingsCallout tone="warning" title="Input test unavailable">
            <p className="leading-6">{previewError}</p>
          </SettingsCallout>
        ) : null}
      </SettingsBlock>
    </SettingsCard>
  );
}
