import type {
  RecordingId,
  TranscriptEdit,
  TranscriptSegment,
  TranscriptSpeakerAssignment,
  TranscriptUtteranceList,
} from "@/types";
import { changesOnly } from "./changesOnly";
import api from "./client";

export const updateTranscriptSegmentSpeaker = async (
  recordingId: RecordingId,
  segmentIndex: number,
  assignment: TranscriptSpeakerAssignment,
): Promise<void> => {
  await api.put(`/transcripts/${recordingId}/segments/${segmentIndex}`, {
    new_speaker_name: assignment.name,
    global_speaker_id: assignment.globalSpeakerId,
    diarization_label: assignment.diarizationLabel,
  });
};

export const updateTranscriptUtteranceSpeaker = async (
  recordingId: RecordingId,
  utteranceId: string,
  assignment: TranscriptSpeakerAssignment,
  expectedRevision?: number,
  heldRevision?: number,
): Promise<TranscriptEdit> => {
  const response = await api.patch<TranscriptEdit>(
    `/transcripts/${recordingId}/utterances/${utteranceId}/speaker`,
    {
      new_speaker_name: assignment.name,
      global_speaker_id: assignment.globalSpeakerId,
      diarization_label: assignment.diarizationLabel,
      scope: assignment.scope,
      ...(expectedRevision !== undefined ? { expected_revision: expectedRevision } : {}),
    },
    changesOnly(heldRevision),
  );
  return response.data;
};

export const getTranscriptUtterances = async (
  recordingId: RecordingId,
  afterRevision?: number,
  signal?: AbortSignal,
): Promise<TranscriptUtteranceList> => {
  const params = new URLSearchParams();

  if (afterRevision !== undefined) {
    params.set("after_revision", String(afterRevision));
  }

  const suffix = params.toString();
  const url = `/transcripts/${recordingId}/utterances${suffix ? `?${suffix}` : ""}`;
  const response = signal
    ? await api.get<TranscriptUtteranceList>(url, { signal })
    : await api.get<TranscriptUtteranceList>(url);
  return response.data;
};

export const updateTranscriptSegmentText = async (
  recordingId: RecordingId,
  segmentIndex: number,
  text: string,
): Promise<void> => {
  await api.put(`/transcripts/${recordingId}/segments/${segmentIndex}/text`, {
    text,
  });
};

export const updateTranscriptUtteranceText = async (
  recordingId: RecordingId,
  utteranceId: string,
  text: string,
  expectedRevision?: number,
  heldRevision?: number,
): Promise<TranscriptEdit> => {
  const response = await api.patch<TranscriptEdit>(
    `/transcripts/${recordingId}/utterances/${utteranceId}/text`,
    { text, expected_revision: expectedRevision },
    changesOnly(heldRevision),
  );
  return response.data;
};

export const findAndReplace = async (
  recordingId: RecordingId,
  find: string,
  replace: string,
  options: { caseSensitive?: boolean; useRegex?: boolean } = {},
  heldRevision?: number,
): Promise<TranscriptEdit> => {
  const response = await api.post<TranscriptEdit>(
    `/transcripts/${recordingId}/replace`,
    {
      find_text: find,
      replace_text: replace,
      case_sensitive: options.caseSensitive ?? false,
      use_regex: options.useRegex ?? false,
    },
    changesOnly(heldRevision),
  );
  return response.data;
};

export const updateTranscriptSegments = async (
  recordingId: RecordingId,
  segments: TranscriptSegment[],
): Promise<void> => {
  await api.put(`/transcripts/${recordingId}/segments`, { segments });
};

/**
 * Moves whole speakers to the background as noise, or restores them (#1204).
 * Their lines leave notes, chat, search and analytics; nothing is deleted.
 * Only a processed recording takes the change.
 */
export const setSpeakersBackground = async (
  recordingId: RecordingId,
  diarizationLabels: string[],
  background: boolean,
): Promise<void> => {
  await api.post(
    `/transcripts/${recordingId}/speakers/background`,
    { diarization_labels: diarizationLabels, background },
    changesOnly(),
  );
};

/** Moves one line to the background, or restores it, whatever its speaker. */
export const setUtteranceBackground = async (
  recordingId: RecordingId,
  utteranceId: string,
  background: boolean,
  expectedRevision?: number,
): Promise<void> => {
  await api.patch(
    `/transcripts/${recordingId}/utterances/${utteranceId}/background`,
    {
      background,
      ...(expectedRevision !== undefined ? { expected_revision: expectedRevision } : {}),
    },
    changesOnly(),
  );
};
