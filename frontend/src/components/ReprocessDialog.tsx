"use client";

import { useEffect, useState } from "react";
import { useOnDepsChange } from "@/lib/useOnDepsChange";
import { RefreshCw, AlertTriangle, Info } from "lucide-react";
import Button from "@/components/ui/Button";
import Modal from "@/components/ui/Modal";
import Select from "@/components/ui/Select";
import SpeakerCapField from "@/components/SpeakerCapField";
import RecordingLanguageField from "@/components/RecordingLanguageField";
import { getRecording, getSettings, reprocessRecording } from "@/lib/api";
import { useNotificationStore } from "@/lib/notificationStore";
import {
  ENDPOINT_ENGINE,
  ENDPOINT_PROVIDER_LABELS,
  endpointModel,
  endpointProvider,
  isEndpointEngine,
} from "@/lib/transcriptionEngines";
import {
  FinalTranscriptionEngine,
  Recording,
  RecordingId,
  ReprocessRequest,
  TranscriptionEndpointProvider,
} from "@/types";

type TranscriptionBackend = FinalTranscriptionEngine;

const WHISPER_MODEL_SIZES = [
  "turbo",
  "large",
  "medium",
  "small",
  "base",
  "tiny",
];

const PARAKEET_MODEL = "parakeet-tdt-0.6b-v3";
/** Shown until the install's own size has loaded, or when it can't be read. */
const DEFAULT_WHISPER_MODEL_SIZE = "turbo";

interface ReprocessDialogProps {
  recordingId: RecordingId;
  isOpen: boolean;
  onClose: () => void;
  /** The engine the dialog opens on, unless the transcription endpoint is on. */
  defaultBackend?: TranscriptionBackend;
  /** The recording's current speaker cap, so the field opens showing it. */
  currentMaxSpeakers?: number | null;
  /** The recording's language (null: the owner's setting), so the field opens showing it. */
  currentTranscriptionLanguage?: string | null;
  /**
   * The recording failed, so this retries it rather than reprocessing a
   * finished meeting at another quality.
   */
  failed?: boolean;
  /**
   * A failed recording still shows a transcript from an earlier run, such as
   * the one a failed reprocess kept, which a retry replaces. A finished
   * recording always has one. The live lines of a first pass that failed
   * before publishing are not one: the retry keeps them (the transcript's
   * `retry_keeps_lines`). Left out for a failed recording, as the rail does,
   * the dialog reads the recording to find out, and warns until it knows
   * there is none.
   */
  hasTranscript?: boolean;
}

/**
 * What a retry would replace: a retained publication, or lines and text left
 * from a run, unless the server says the retry keeps them (#1274).
 */
const retryReplacesTranscript = (recording: Recording): boolean =>
  recording.transcript?.retry_keeps_lines !== true &&
  (recording.previous_publication_available === true ||
    (recording.transcript?.segments?.length ?? 0) > 0 ||
    Boolean(recording.transcript?.text?.trim()));

// An ordinary reprocess keeps the notes until new ones are written
// (clear_previous_reprocess_state in backend/utils/reprocess_publication.py).
const REPLACES_WARNING =
  "Reprocessing replaces the current transcript and speakers for this " +
  "recording, so the corrections and speaker names you made are lost. The " +
  "meeting notes stay until processing writes new ones, and any edits to them " +
  "are lost then. Your own notes, tags and documents are kept.";
// A recording that used word settling keeps its lines, speakers and names
// when it is queued, and its notes are cleared then
// (_reset_generated_recording_state in the recordings endpoints' helpers.py).
const SETTLED_WARNING =
  "Reprocessing makes the transcript and speakers for this recording again, " +
  "and keeps the corrections, splits and speaker names you made. The meeting " +
  "notes are cleared at once and written again when processing finishes, so " +
  "any edits to them are lost. Your own notes, tags and documents are kept.";
const RETRY_NOTE =
  "Processing runs again on this recording's audio. Your own notes, tags and " +
  "documents are kept.";

export default function ReprocessDialog({
  recordingId,
  isOpen,
  onClose,
  defaultBackend = "whisper",
  currentMaxSpeakers = null,
  currentTranscriptionLanguage = null,
  failed = false,
  hasTranscript,
}: ReprocessDialogProps) {
  // The engine picked in this dialog; null follows the default, which is the
  // transcription endpoint while an administrator has it on (#1086).
  const [pickedBackend, setPickedBackend] = useState<TranscriptionBackend | null>(
    null,
  );
  // The transcription endpoint's provider and model; null while it is off.
  const [endpoint, setEndpoint] = useState<{
    provider: TranscriptionEndpointProvider;
    model: string;
  } | null>(null);
  // The size picked in this dialog; null follows the install's (issue #839).
  const [whisperModelSize, setWhisperModelSize] = useState<string | null>(null);
  const [installModelSize, setInstallModelSize] = useState<string | null>(null);
  const [maxSpeakers, setMaxSpeakers] = useState<number | null>(
    currentMaxSpeakers,
  );
  const [language, setLanguage] = useState<string | null>(
    currentTranscriptionLanguage,
  );
  const [isSubmitting, setIsSubmitting] = useState<boolean>(false);
  // What the read below found; null until it answers.
  const [read, setRead] = useState<{ replaces: boolean; settled: boolean } | null>(
    null,
  );
  const { addNotification } = useNotificationStore();
  // A finished recording opens only from the rail, whose list carries no
  // transcript, so the dialog reads whether it used word settling.
  const readsRecording = !failed || hasTranscript === undefined;

  useOnDepsChange(
    [isOpen, defaultBackend, currentMaxSpeakers, currentTranscriptionLanguage],
    () => {
      if (isOpen) {
        setPickedBackend(null);
        setWhisperModelSize(null);
        setMaxSpeakers(currentMaxSpeakers);
        setLanguage(currentTranscriptionLanguage);
        setIsSubmitting(false);
      }
    },
  );

  useOnDepsChange([isOpen, recordingId], () => setRead(null));

  useEffect(() => {
    if (!isOpen || !readsRecording) return;
    let active = true;
    getRecording(recordingId)
      .then((recording) => {
        if (!active) return;
        setRead({
          replaces: retryReplacesTranscript(recording),
          settled: recording.transcript?.settling_required === true,
        });
      })
      .catch((error: unknown) => {
        console.error(error);
        // Unknown, so the general warning stays.
        if (active) setRead({ replaces: true, settled: false });
      });
    return () => {
      active = false;
    };
  }, [isOpen, readsRecording, recordingId]);
  const warnsOfReplacing = !failed || (hasTranscript ?? read?.replaces ?? true);
  // The general warning until the read says the recording used word settling.
  const keepsCorrections = !failed && read?.settled === true;

  // Read on every open, so a size an administrator changed since shows.
  useEffect(() => {
    if (!isOpen) return;
    let active = true;
    getSettings()
      .then((settings) => {
        if (!active) return;
        const size = settings.whisper_model_size;
        if (size && WHISPER_MODEL_SIZES.includes(size)) {
          setInstallModelSize(size);
        }
        setEndpoint(
          settings.transcription_endpoint_enabled
            ? { provider: endpointProvider(settings), model: endpointModel(settings) }
            : null,
        );
      })
      .catch(console.error);
    return () => {
      active = false;
    };
  }, [isOpen]);

  const shownModelSize =
    whisperModelSize ?? installModelSize ?? DEFAULT_WHISPER_MODEL_SIZE;
  const backend: TranscriptionBackend =
    pickedBackend ?? endpoint?.provider ?? defaultBackend;
  const onEndpoint = isEndpointEngine(backend);

  if (!isOpen) return null;

  const handleConfirm = async () => {
    setIsSubmitting(true);

    let body: ReprocessRequest;
    if (isEndpointEngine(backend)) {
      body = { transcription_backend: backend };
    } else if (backend === "whisper") {
      body = {
        transcription_backend: "whisper",
        whisper_model_size: shownModelSize,
      };
    } else {
      body = {
        transcription_backend: "parakeet",
        parakeet_model: PARAKEET_MODEL,
      };
    }

    // Always sent, so clearing the field genuinely clears the cap rather than
    // leaving the previous one in place.
    body.max_speakers = maxSpeakers;
    // Sent the same way, so "Your default" returns the recording to the
    // owner's setting. Parakeet takes no language, so the recording keeps its.
    if (backend !== "parakeet") body.transcription_language = language;

    try {
      const updatedRecording = await reprocessRecording(recordingId, body);
      addNotification({
        message: failed ? "Processing started again." : "Recording reprocessing started.",
        type: "success",
      });
      // The rail and the recording's page refresh on this.
      window.dispatchEvent(
        new CustomEvent("recording-updated", { detail: { id: updatedRecording.id } }),
      );
      onClose();

        } catch (err: unknown) {
      const message =
        err && typeof err === "object" && "response" in err
          ? ((err as { response?: { data?: { detail?: unknown } } }).response
              ?.data?.detail as string | undefined)
          : undefined;
      addNotification({
        type: "error",
        message: message || "Failed to start reprocessing. Please try again.",
      });
      setIsSubmitting(false);
    }
  };

  return (
    <Modal
      open
      onClose={onClose}
      // Reprocessing is destructive and cannot be interrupted once dispatched,
      // so the dialog stops accepting a dismissal while the request is away.
      dismissible={!isSubmitting}
      size="sm"
      title={failed ? "Retry processing" : "Reprocess at higher quality"}
      footer={
        <>
          <Button variant="ghost" onClick={onClose} disabled={isSubmitting}>
            Cancel
          </Button>
          <Button
            variant="primary"
            onClick={handleConfirm}
            disabled={isSubmitting}
            loading={isSubmitting}
            iconLeft={<RefreshCw aria-hidden="true" className="w-4 h-4" />}
          >
            {failed
              ? isSubmitting ? "Retrying..." : "Retry"
              : isSubmitting ? "Reprocessing..." : "Reprocess"}
          </Button>
        </>
      }
    >
      <div className="space-y-4">
        <Select
          label="Transcription engine"
          value={backend}
          onChange={(e) =>
            setPickedBackend(e.target.value as TranscriptionBackend)
          }
          disabled={isSubmitting}
        >
          {endpoint && (
            <option value={endpoint.provider}>Transcription endpoint</option>
          )}
          <option value="whisper">Whisper</option>
          <option value="parakeet">Parakeet (NVIDIA)</option>
        </Select>

        {/* Model selection */}
        {onEndpoint ? (
          <div className="flex gap-3 rounded-lg border border-status-info-border bg-status-info-bg p-4">
            <Info aria-hidden="true" className="mt-0.5 h-5 w-5 shrink-0 text-status-info-fg" />
            <p className="text-sm text-status-info-fg">
              This recording&apos;s audio is sent to{" "}
              {endpoint && endpoint.provider !== ENDPOINT_ENGINE
                ? `${ENDPOINT_PROVIDER_LABELS[endpoint.provider]}, the transcription endpoint`
                : "the transcription endpoint"}{" "}
              your administrator set up
              {endpoint?.model ? (
                <>
                  {" "}(model <span className="font-mono">{endpoint.model}</span>)
                </>
              ) : null}
              , outside this server. Speakers are still found on this server.
            </p>
          </div>
        ) : backend === "whisper" ? (
          <Select
            label="Whisper Model Size"
            value={shownModelSize}
            onChange={(e) => setWhisperModelSize(e.target.value)}
            disabled={isSubmitting}
          >
            {WHISPER_MODEL_SIZES.map((size) => (
              <option key={size} value={size}>
                {size.charAt(0).toUpperCase() + size.slice(1)}
              </option>
            ))}
          </Select>
        ) : (
          <div>
            <label className="mb-2 block text-sm font-medium text-contrast-muted">
              Parakeet Model
            </label>
            <div className="flex items-center gap-4 rounded-lg border border-surface-border bg-surface-inset p-4">
              <div className="flex-1">
                <div className="font-semibold text-foreground">
                  {PARAKEET_MODEL}
                </div>
                <p className="mt-1 text-xs text-contrast-helper">
                  Model used for transcription.
                </p>
              </div>
            </div>
          </div>
        )}

        <RecordingLanguageField
          value={language}
          onChange={setLanguage}
          backend={onEndpoint ? "whisper" : backend}
          disabled={isSubmitting}
          idPrefix="reprocess-language"
        />

        <SpeakerCapField
          value={maxSpeakers}
          onCommit={setMaxSpeakers}
          disabled={isSubmitting}
          idPrefix="reprocess-speaker-cap"
        />

        {/* Destructive only when there is a transcript to replace: a failed
            recording usually has none. */}
        {warnsOfReplacing ? (
          <div className="flex gap-3 rounded-lg border border-status-warning-border bg-status-warning-bg p-4">
            <AlertTriangle aria-hidden="true" className="mt-0.5 h-5 w-5 shrink-0 text-status-warning-fg" />
            <p className="text-sm text-status-warning-fg">
              {keepsCorrections ? SETTLED_WARNING : REPLACES_WARNING}
            </p>
          </div>
        ) : (
          <div className="flex gap-3 rounded-lg border border-status-info-border bg-status-info-bg p-4">
            <Info aria-hidden="true" className="mt-0.5 h-5 w-5 shrink-0 text-status-info-fg" />
            <p className="text-sm text-status-info-fg">{RETRY_NOTE}</p>
          </div>
        )}
      </div>
    </Modal>
  );
}
