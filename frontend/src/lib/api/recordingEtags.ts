import type { Recording } from "@/types";

const etags = new WeakMap<Recording, string>();

export const rememberRecordingEtag = (recording: Recording, etag: string | undefined) => {
  if (etag) etags.set(recording, etag);
};

/** The ETag a recording was read with, for its next check; null when it had none. */
export const recordingEtag = (recording: Recording): string | null =>
  etags.get(recording) ?? null;
