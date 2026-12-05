import type { ImportFile, JoinedImport, RecordingId } from "@/types";
import { importPartCount } from "@/lib/importBatch";

import { discardRecordingCapture } from "./capture";
import api from "./client";
import { appendImportOptions, type ImportInitOptions, sendImportParts } from "./importParts";

export interface JoinedImportOptions extends ImportInitOptions {
  /** File `index` starts to send; the files go one at a time, in order. */
  onFileStart?: (index: number) => void;
  /** The share of file `index` sent so far, 0 to 100. */
  onFileProgress?: (index: number, progress: number) => void;
  /** File `index` could not be sent; the join leaves it out. */
  onFileFailed?: (index: number, error: unknown) => void;
}

/**
 * Import `files` joined, in this order, into one recording (#993).
 *
 * Each file is sent in turn. A file that fails to send is reported through
 * `onFileFailed` and left out of the join, with a note where it would have
 * begun; the rest carry on. When none arrives, the import is discarded and
 * the last failure thrown. The recording's date is `recordedAt` when given,
 * else the earliest of the files' own dates.
 */
export const importJoinedAudio = async (
  files: File[],
  options?: JoinedImportOptions,
): Promise<JoinedImport> => {
  const params = appendImportOptions(new URLSearchParams(), options);
  const init = await api.post<JoinedImport>(
    `/recordings/import/joined/init?${params.toString()}`,
    {
      files: files.map((file) => ({
        filename: file.name,
        size_bytes: file.size,
        part_count: importPartCount(file.size),
        modified_at: new Date(file.lastModified).toISOString(),
      })),
    },
  );
  const { recording } = init.data;

  let arrived = 0;
  let lastFailure: unknown = null;
  for (const [index, layout] of init.data.files.entries()) {
    options?.onFileStart?.(index);
    try {
      await sendImportParts(recording.id, files[index], layout.first_sequence, (progress) =>
        options?.onFileProgress?.(index, progress),
      );
      arrived += 1;
    } catch (error: unknown) {
      lastFailure = error;
      options?.onFileFailed?.(index, error);
    }
  }
  if (arrived === 0) {
    // As a single import: nothing can finish it now (issue #569).
    await discardRecordingCapture(recording.id, "import_failed").catch(() => {});
    throw lastFailure;
  }

  const finalized = await api.post<JoinedImport>(
    `/recordings/import/joined/finalize?recording_id=${recording.id}`,
  );
  return finalized.data;
};

/**
 * The files a joined import was made from, in order, with where each begins
 * in the recording or why it was left out. Empty for any other recording.
 */
export const getImportFiles = async (recordingId: RecordingId): Promise<ImportFile[]> => {
  const response = await api.get<ImportFile[]>(`/recordings/${recordingId}/import-files`);
  return response.data;
};
