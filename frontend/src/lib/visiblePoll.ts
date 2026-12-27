import { useEffect, useRef } from "react";

import { RecordingStatus, type Recording } from "@/types";

const isHidden = () => document.visibilityState === "hidden";

/**
 * Calls `poll` every `intervalMs` while the tab is on screen, until the
 * function it returns is called.
 *
 * Hidden, the tab calls it only while `whileHidden` says something still needs
 * it. When the tab comes back, a call that fell due in the meantime is made at
 * once.
 */
export function pollWhileVisible(
  poll: () => void,
  intervalMs: number,
  whileHidden: () => boolean = () => false,
): () => void {
  let timer: ReturnType<typeof setInterval>;
  let last = Date.now();
  const run = () => {
    last = Date.now();
    poll();
  };
  const start = () => {
    timer = setInterval(() => {
      if (!isHidden() || whileHidden()) run();
    }, intervalMs);
  };
  const onVisibilityChange = () => {
    if (isHidden() || Date.now() - last < intervalMs) return;
    clearInterval(timer);
    run();
    start();
  };
  start();
  document.addEventListener("visibilitychange", onVisibilityChange);
  return () => {
    clearInterval(timer);
    document.removeEventListener("visibilitychange", onVisibilityChange);
  };
}

/** {@link pollWhileVisible} for a component, reading the latest `whileHidden`. */
export function useVisiblePoll(poll: () => void, intervalMs: number, whileHidden: boolean): void {
  const needed = useRef(whileHidden);
  useEffect(() => {
    needed.current = whileHidden;
  }, [whileHidden]);
  useEffect(() => pollWhileVisible(poll, intervalMs, () => needed.current), [poll, intervalMs]);
}

const UNDER_WAY: ReadonlySet<RecordingStatus> = new Set([
  RecordingStatus.UPLOADING,
  RecordingStatus.PAUSED,
  RecordingStatus.QUEUED,
  RecordingStatus.PROCESSING,
]);

/**
 * Whether a recording is live, being processed, or having its notes written.
 * A tab showing one keeps reading it while hidden: that read is what tells the
 * person it has finished.
 */
export const isRecordingUnderWay = (
  recording: Pick<Recording, "status"> & Partial<Pick<Recording, "transcript" | "notes_status">>,
): boolean =>
  UNDER_WAY.has(recording.status) ||
  (recording.transcript?.notes_status ?? recording.notes_status) === "generating";
