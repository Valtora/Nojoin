import { useCallback, useEffect, useRef, useState } from "react";

import { useUnsavedNoteWarning } from "@/lib/notes/useUnsavedNoteWarning";
import type { NotesSaveOutcome } from "@/lib/notesSave";
import { useNotificationStore } from "@/lib/notificationStore";

const NOTICE_ID = "notes-save-waiting";

/** How long a waiting save waits when no run is known of, doubling to the maximum. */
export const NOTES_RETRY_MS = 5_000;
const MAX_NOTES_RETRY_MS = 60_000;

/** Why a save waits: a run will write the notes, or the server did not save it. */
export type NotesWaitReason = "run" | "failure";

const WAITING_MESSAGES: Record<NotesWaitReason, string> = {
  run: "Your change to the notes is not saved yet: the meeting is being processed or its notes are being generated. Keep this page open, and Nojoin saves it once that has finished.",
  failure:
    "Your change to the notes is not saved yet: the server could not save it. Keep this page open, and Nojoin tries again.",
};

interface HeldSave {
  /** The text that is not saved. */
  notes: string;
  /** Sends it, or settles its promise when a newer save takes its place. */
  send: () => void;
  supersede: () => void;
}

/**
 * A save of the typed notes that could not go through yet, because a run under
 * way will write them (`notes_busy`). It waits here, the latest one only, and
 * is sent again once the run has ended, at intervals while the page knows of no
 * run, or when the user asks. The notice and the page's leave warning stay
 * until it is saved, conflicts with newer notes or the user leaves.
 */
export function useWaitingNotesSave(runUnderWay: boolean) {
  const { addNotification, dismissToast } = useNotificationStore();
  const [held, setHeld] = useState<HeldSave | null>(null);
  // The save to send, null while it is on its way.
  const readyRef = useRef<HeldSave | null>(null);
  const waitingRef = useRef(false);
  const noticeRef = useRef<NotesWaitReason | null>(null);
  const attemptsRef = useRef(0);
  const leftRef = useRef(false);
  useUnsavedNoteWarning(held !== null);

  const send = useCallback(() => {
    const ready = readyRef.current;
    readyRef.current = null;
    ready?.send();
  }, []);

  /** A newer save takes over. Until it ends, nothing is saved yet. */
  const supersede = useCallback(() => {
    const ready = readyRef.current;
    readyRef.current = null;
    ready?.supersede();
  }, []);

  /** Saved, in conflict or left: nothing waits. */
  const settle = useCallback(() => {
    supersede();
    attemptsRef.current = 0;
    if (!waitingRef.current) return;
    waitingRef.current = false;
    noticeRef.current = null;
    setHeld(null);
    dismissToast(NOTICE_ID);
  }, [dismissToast, supersede]);

  const hold = (
    notes: string,
    reason: NotesWaitReason,
    sendAgain: () => Promise<NotesSaveOutcome>,
  ): Promise<NotesSaveOutcome> => {
    if (leftRef.current) {
      // The user left before the answer came, so nothing will send it again.
      addNotification({
        type: "warning",
        persistent: true,
        message:
          "Your last change to a meeting's notes was not saved: the meeting was being processed or its notes were being generated when you left its page.",
        actions: [
          {
            label: "Copy the notes",
            variant: "primary",
            onClick: () => void navigator.clipboard?.writeText(notes).catch(() => undefined),
          },
        ],
      });
      return Promise.resolve({ status: "failed" });
    }
    return new Promise((resolve) => {
      const waiting: HeldSave = {
        notes,
        send: () => resolve(sendAgain()),
        supersede: () => resolve({ status: "superseded" }),
      };
      readyRef.current = waiting;
      waitingRef.current = true;
      setHeld(waiting);
      // Once for each reason, so that closing the notice is respected.
      if (noticeRef.current === reason) return;
      noticeRef.current = reason;
      dismissToast(NOTICE_ID);
      addNotification({
        id: NOTICE_ID,
        type: "warning",
        persistent: true,
        message: WAITING_MESSAGES[reason],
        actions: [
          {
            label: "Try again",
            variant: "primary",
            onClick: () => {
              // Refused again, it says so again.
              noticeRef.current = null;
              send();
            },
          },
        ],
      });
    });
  };

  // The run this page followed has ended.
  const wasUnderWay = useRef(runUnderWay);
  useEffect(() => {
    if (wasUnderWay.current && !runUnderWay) send();
    wasUnderWay.current = runUnderWay;
  }, [runUnderWay, send]);

  // A run the page never saw, or one that ended before it looked, ends without
  // a sign here, and so does whatever kept the server from saving.
  useEffect(() => {
    if (held === null || runUnderWay) return;
    const delay = Math.min(NOTES_RETRY_MS * 2 ** attemptsRef.current, MAX_NOTES_RETRY_MS);
    const timer = setTimeout(() => {
      attemptsRef.current += 1;
      send();
    }, delay);
    return () => clearTimeout(timer);
  }, [held, runUnderWay, send]);

  useEffect(() => {
    leftRef.current = false;
    return () => {
      leftRef.current = true;
      settle();
    };
  }, [settle]);

  return {
    /** The typed notes not saved yet, or null. */
    waitingNotes: held?.notes ?? null,
    isWaiting: () => waitingRef.current,
    hold,
    settle,
    supersede,
  };
}
