import type {
  CalendarEventLink,
  Recording,
  RecordingId,
  RecordingInfo,
  RecordingInitResponse,
  ReprocessRequest,
} from "@/types";
import { discardRecordingCapture } from "./capture";
import api, { API_BASE_URL } from "./client";
import { rememberRecordingEtag } from "./recordingEtags";
import { appendImportOptions, type ImportInitOptions, sendImportParts } from "./importParts";

export interface RecordingFilters {
  /** Rows to pass over, for the next page of the list. */
  skip?: number;
  /** Rows in this page. The server's default is 100. */
  limit?: number;
  /** Matches titles, tags, speaker names and transcript text, on the server. */
  q?: string;
  start_date?: string;
  end_date?: string;
  speaker_ids?: number[];
  tag_ids?: number[];
  include_archived?: boolean;
  include_deleted?: boolean;
  only_archived?: boolean;
  only_deleted?: boolean;
}

/** The last reply to one list request, kept for as long as its ETag answers 304. */
interface HeldList {
  etag: string;
  rows: Recording[];
}

// By query string, oldest first. Enough for the rail's list and the dashboard's,
// with a search or a longer range beside them.
const heldLists = new Map<string, HeldList>();
const MAX_HELD_LISTS = 4;

const holdList = (query: string, held: HeldList) => {
  heldLists.delete(query);
  heldLists.set(query, held);
  if (heldLists.size > MAX_HELD_LISTS) {
    heldLists.delete(heldLists.keys().next().value!);
  }
};

/**
 * The meetings a query lists. The rows of a repeated query are sent again only
 * when something they show has changed; the caller gets them either way.
 */
export const getRecordings = async (
  filters?: RecordingFilters,
): Promise<Recording[]> => {
  const params = new URLSearchParams();

  if (filters) {
    if (filters.skip) params.append("skip", filters.skip.toString());
    if (filters.limit) params.append("limit", filters.limit.toString());
    if (filters.q) params.append("q", filters.q);
    if (filters.start_date) params.append("start_date", filters.start_date);
    if (filters.end_date) params.append("end_date", filters.end_date);
    if (filters.speaker_ids) {
      filters.speaker_ids.forEach((id) =>
        params.append("speaker_ids", id.toString()),
      );
    }
    if (filters.tag_ids) {
      filters.tag_ids.forEach((id) => params.append("tag_ids", id.toString()));
    }
    if (filters.include_archived) params.append("include_archived", "true");
    if (filters.include_deleted) params.append("include_deleted", "true");
    if (filters.only_archived) params.append("only_archived", "true");
    if (filters.only_deleted) params.append("only_deleted", "true");
  }

  const query = params.toString();
  const held = heldLists.get(query);
  const response = await api.get<Recording[]>(
    `/recordings/?${query}`,
    held && ifChangedSince(held.etag),
  );
  if (held && response.status === 304) return held.rows;
  const etag = response.headers?.etag;
  if (etag) holdList(query, { etag, rows: response.data });
  return response.data;
};

/** A request that takes 304 for an answer: nothing has changed since `etag`. */
const ifChangedSince = (etag: string) => ({
  headers: { "If-None-Match": etag },
  validateStatus: (status: number) => (status >= 200 && status < 300) || status === 304,
});

/**
 * A recording without its transcript's lines: `has_lines` says whether there are
 * any, and {@link getTranscriptUtterances} reads them.
 */
export const getRecording = async (id: RecordingId): Promise<Recording> => {
  const response = await api.get<Recording>(`/recordings/${id}`, WITHOUT_LINES);
  rememberRecordingEtag(response.data, response.headers?.etag);
  return response.data;
};

const WITHOUT_LINES = { params: { lines: false } };

/**
 * The recording as {@link getRecording} reads it and its ETag, or null when the
 * server answers 304: neither its status nor its transcript has changed since
 * `etag` was read.
 */
export const getRecordingIfChanged = async (
  id: RecordingId,
  etag: string | null,
): Promise<{ recording: Recording; etag: string | null } | null> => {
  const response = await api.get<Recording>(`/recordings/${id}`, {
    ...WITHOUT_LINES,
    ...(etag && ifChangedSince(etag)),
  });
  if (response.status === 304) return null;
  return { recording: response.data, etag: response.headers.etag ?? null };
};

export const initRecording = async (name?: string): Promise<RecordingInitResponse> => {
  const params = new URLSearchParams();

  if (name?.trim()) {
    params.set("name", name.trim());
  }

  const suffix = params.toString();
  const response = await api.post<RecordingInitResponse>(
    `/recordings/init${suffix ? `?${suffix}` : ""}`,
  );
  return response.data;
};

export const linkRecordingCalendarEvent = async (
  recordingId: RecordingId,
  calendarEventId: number | null,
): Promise<Recording> => {
  const response = await api.put<Recording>(
    `/recordings/${recordingId}/calendar-event`,
    { calendar_event_id: calendarEventId },
  );
  return response.data;
};

export const getRecordingCalendarEventCandidates = async (
  recordingId: RecordingId,
): Promise<CalendarEventLink[]> => {
  const response = await api.get<CalendarEventLink[]>(
    `/recordings/${recordingId}/calendar-event/candidates`,
  );
  return response.data;
};

export const deleteRecording = async (id: RecordingId): Promise<void> => {
  await api.delete(`/recordings/${id}`);
};

export const renameRecording = async (
  id: RecordingId,
  name: string,
): Promise<Recording> => {
  const response = await api.patch<Recording>(`/recordings/${id}`, { name });
  return response.data;
};

/** Sets the recording's language; null returns it to the owner's setting. */
export const setRecordingTranscriptionLanguage = async (
  id: RecordingId,
  transcriptionLanguage: string | null,
): Promise<Recording> => {
  const response = await api.patch<Recording>(`/recordings/${id}`, {
    transcription_language: transcriptionLanguage,
  });
  return response.data;
};

export const reprocessRecording = async (
  id: RecordingId,
  body: ReprocessRequest,
): Promise<Recording> => {
  const response = await api.post<Recording>(
    `/recordings/${id}/reprocess`,
    body,
  );
  return response.data;
};

export const getRecordingStreamUrl = (id: RecordingId): string => {
  return `${API_BASE_URL}/recordings/${id}/stream`;
};

export const getCapturePlaybackUrl = (id: RecordingId, sequence: number): string =>
  `${API_BASE_URL}/recordings/${id}/capture-stream?sequence=${sequence}`;

export const archiveRecording = async (id: RecordingId): Promise<Recording> => {
  const response = await api.post<Recording>(`/recordings/${id}/archive`);
  return response.data;
};

export const restoreRecording = async (id: RecordingId): Promise<Recording> => {
  const response = await api.post<Recording>(`/recordings/${id}/restore`);
  return response.data;
};

export const softDeleteRecording = async (id: RecordingId): Promise<Recording> => {
  const response = await api.post<Recording>(`/recordings/${id}/soft-delete`);
  return response.data;
};

export const permanentlyDeleteRecording = async (id: RecordingId): Promise<void> => {
  await api.delete(`/recordings/${id}/permanent`);
};

export const getRecordingInfo = async (
  recordingId: RecordingId,
): Promise<RecordingInfo> => {
  const response = await api.get<RecordingInfo>(`/recordings/${recordingId}/info`);
  return response.data;
};

export interface ImportAudioOptions extends ImportInitOptions {
  onUploadProgress?: (progress: number) => void;
}

export const importAudio = async (
  file: File,
  options?: ImportAudioOptions,
): Promise<Recording> => {
  // Every file goes in parts, which passes proxies' request size limits
  // (Cloudflare's included) and survives a dropped connection between parts.
  const initParams = appendImportOptions(
    new URLSearchParams({ filename: file.name }),
    options,
  );

  const initResponse = await api.post<Recording>(
    `/recordings/import/chunked/init?${initParams.toString()}`,
  );
  const recording = initResponse.data;

  try {
    await sendImportParts(recording.id, file, 1, (progress) =>
      // Short of 100% until finalized.
      options?.onUploadProgress?.(Math.min(progress, 99)),
    );
  } catch (error: unknown) {
    // Nothing can finish this import now, and trying again starts a new one,
    // so the parts that arrived would otherwise sit in the list as an import
    // still uploading (issue #569). Only before finalize: a finalize whose
    // answer was lost may have queued the recording, which must stay.
    await discardRecordingCapture(recording.id, "import_failed").catch(() => {});
    throw error;
  }

  const finalizeResponse = await api.post<Recording>(
    `/recordings/import/chunked/finalize?recording_id=${recording.id}`,
  );

  if (options?.onUploadProgress) {
    options.onUploadProgress(100);
  }

  return finalizeResponse.data;
};

/**
 * The signed-in user's imports that stopped before their upload finished, as
 * the server judges them (`import_stalled`): the page sending each went away.
 */
export const getStalledImports = async (): Promise<Recording[]> => {
  const response = await api.get<Recording[]>("/recordings/?status=UPLOADING&user=me");
  return response.data.filter((recording) => recording.import_stalled === true);
};

export const getSupportedAudioFormats = (): string[] => {
  return [
    ".wav",
    ".mp3",
    ".m4a",
    ".aac",
    ".webm",
    ".ogg",
    ".flac",
    ".mp4",
    ".wma",
    ".opus",
    // Media containers: the backend reads their audio track only.
    ".mkv",
    ".mka",
    ".mov",
    ".avi",
    ".m4v",
    ".ts",
    ".mts",
    ".mpg",
    ".mpeg",
    ".3gp",
  ];
};

/**
 * What a batch recording action did, as the server counts it: the recordings
 * it changed, by id, and how many of those asked for it left as they were.
 */
export interface BatchRecordingResult {
  count: number;
  skipped: number;
  recording_ids: RecordingId[];
}

export const batchArchiveRecordings = async (
  ids: RecordingId[],
): Promise<BatchRecordingResult> => {
  const response = await api.post<BatchRecordingResult>("/recordings/batch/archive", {
    recording_ids: ids,
  });
  return response.data;
};

/** Back to Recordings, from Archived or from the bin, as a single restore does. */
export const batchRestoreRecordings = async (
  ids: RecordingId[],
): Promise<BatchRecordingResult> => {
  const response = await api.post<BatchRecordingResult>("/recordings/batch/restore", {
    recording_ids: ids,
  });
  return response.data;
};

export const batchSoftDeleteRecordings = async (
  ids: RecordingId[],
): Promise<BatchRecordingResult> => {
  const response = await api.post<BatchRecordingResult>(
    "/recordings/batch/soft-delete",
    { recording_ids: ids },
  );
  return response.data;
};

/** Deletes for good only the recordings still in the bin. */
export const batchPermanentlyDeleteRecordings = async (
  ids: RecordingId[],
): Promise<BatchRecordingResult> => {
  const response = await api.post<BatchRecordingResult>("/recordings/batch/permanent", {
    recording_ids: ids,
  });
  return response.data;
};
