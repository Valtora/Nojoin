"use client";

import type { RecordingId } from "@/types";

const SPEAKER_NAMES_CHANGED_EVENT = "speaker-names-changed";

/** Successful naming also changes saved notes containing the previous name. */
export function dispatchSpeakerNamesChanged(recordingId: RecordingId): void {
  window.dispatchEvent(new CustomEvent(SPEAKER_NAMES_CHANGED_EVENT, { detail: { recordingId } }));
}

/** Refresh only the affected meeting; live speech itself does not invalidate sets. */
export function subscribeSpeakerNamesChanged(recordingId: RecordingId, refresh: () => void): () => void {
  const listener = (event: Event) => {
    const detail = (event as CustomEvent<{ recordingId: RecordingId }>).detail;
    if (detail?.recordingId === recordingId) refresh();
  };
  window.addEventListener(SPEAKER_NAMES_CHANGED_EVENT, listener);
  return () => window.removeEventListener(SPEAKER_NAMES_CHANGED_EVENT, listener);
}
