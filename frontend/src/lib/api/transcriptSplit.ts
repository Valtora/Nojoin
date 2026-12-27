import type { RecordingId } from "@/types";
import { changesOnly } from "./changesOnly";
import api from "./client";

/** Split immediately before a genuine word, against the line shown to the person. */
export const splitTranscriptUtterance = async (
  recordingId: RecordingId,
  utteranceId: string,
  beforeWordId: string,
  expectedRevision: number,
): Promise<void> => {
  await api.post(
    `/transcripts/${recordingId}/utterances/${utteranceId}/split`,
    { before_word_id: beforeWordId, expected_revision: expectedRevision },
    changesOnly(),
  );
};
