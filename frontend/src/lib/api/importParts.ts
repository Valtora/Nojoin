// What the single and joined imports share: the options each init takes and
// the parts each file is sent in. Not re-exported from the barrel.
import type { RecordingId } from "@/types";
import { IMPORT_PART_SIZE, importPartCount } from "@/lib/importBatch";

import api from "./client";

export interface ImportInitOptions {
  name?: string;
  recordedAt?: Date;
  /** Optional upper bound on speakers. Omit for auto-detect (the default). */
  maxSpeakers?: number | null;
  /** "auto" or a listed code. Omit to follow the owner's setting (the default). */
  transcriptionLanguage?: string | null;
  /** Tags put on the recording, by name; a name the user has no tag for creates one. */
  tags?: string[];
}

/** The init query for `options`, after anything the caller appended. */
export const appendImportOptions = (
  params: URLSearchParams,
  options?: ImportInitOptions,
): URLSearchParams => {
  if (options?.name) params.append("name", options.name);
  if (options?.recordedAt) params.append("recorded_at", options.recordedAt.toISOString());
  if (options?.maxSpeakers != null) params.append("max_speakers", String(options.maxSpeakers));
  if (options?.transcriptionLanguage != null)
    params.append("transcription_language", options.transcriptionLanguage);
  for (const tag of options?.tags ?? []) params.append("tag", tag);
  return params;
};

/**
 * Send `file` to the import `recordingId` in parts numbered on from
 * `firstSequence`, reporting the share sent, 0 to 100, after each part.
 */
export const sendImportParts = async (
  recordingId: RecordingId,
  file: File,
  firstSequence: number,
  onProgress?: (progress: number) => void,
): Promise<void> => {
  const parts = importPartCount(file.size);
  for (let i = 0; i < parts; i++) {
    const start = i * IMPORT_PART_SIZE;
    const formData = new FormData();
    formData.append("file", file.slice(start, Math.min(start + IMPORT_PART_SIZE, file.size)));
    // Import parts are numbered from 1; browser live capture's segments from 0.
    await api.post(
      `/recordings/import/chunked/segment?recording_id=${recordingId}&sequence=${firstSequence + i}`,
      formData,
      { headers: { "Content-Type": "multipart/form-data" } },
    );
    onProgress?.(Math.round(((i + 1) / parts) * 100));
  }
};
