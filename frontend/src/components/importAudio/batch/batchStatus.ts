import { RecordingStatus, type ImportFile, type Recording } from "@/types";

export type StatusTone = "progress" | "done" | "error" | "muted";

export interface StatusLine {
  label: string;
  tone: StatusTone;
}

/** A recording the batch no longer follows: finished, failed, or gone. */
export const isSettled = (recording: Recording | null | undefined): boolean =>
  recording === null ||
  (recording !== undefined &&
    [RecordingStatus.PROCESSED, RecordingStatus.ERROR, RecordingStatus.CANCELLED].includes(
      recording.status,
    ));

/**
 * Where a recording the batch made has got to. `null` is one deleted
 * meanwhile; `undefined` one not read yet.
 */
export const recordingStatusLine = (recording: Recording | null | undefined): StatusLine => {
  if (recording === null) return { label: "Deleted", tone: "muted" };
  if (recording === undefined) return { label: "Queued", tone: "progress" };
  switch (recording.status) {
    case RecordingStatus.PROCESSED:
      return { label: "Processed", tone: "done" };
    case RecordingStatus.ERROR:
      return { label: recording.processing_step || "Processing failed", tone: "error" };
    case RecordingStatus.CANCELLED:
      return { label: "Cancelled", tone: "muted" };
    case RecordingStatus.PROCESSING: {
      const step = recording.processing_step || "Processing";
      const progress = recording.processing_progress;
      return {
        label: progress ? `${step} ${Math.round(progress)}%` : step,
        tone: "progress",
      };
    }
    default:
      return { label: recording.processing_step || "Queued", tone: "progress" };
  }
};

const clock = (ms: number): string => {
  const total = Math.floor(ms / 1000);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const seconds = String(total % 60).padStart(2, "0");
  return hours > 0
    ? `${hours}:${String(minutes).padStart(2, "0")}:${seconds}`
    : `${minutes}:${seconds}`;
};

/** What became of one file of a joined import, once the join has run. */
export const joinedFileLine = (file: ImportFile): StatusLine | null => {
  if (file.status === "joined") {
    return { label: `Joined, starts at ${clock(file.offset_ms ?? 0)}`, tone: "done" };
  }
  if (file.status === "skipped" || file.status === "missing") {
    return { label: `Left out. ${file.detail ?? ""}`.trim(), tone: "error" };
  }
  return null;
};
