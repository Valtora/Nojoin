import { useCallback, useEffect, useRef, useState } from "react";

import { useUnsavedNoteWarning } from "@/lib/notes/useUnsavedNoteWarning";
import type { NotesSaveOutcome } from "@/lib/notesSave";
import { useNotificationStore } from "@/lib/notificationStore";

const NOTICE_ID = "notes-save-waiting";

/**
 * A save of the notes that the server refused because a run under way will
 * write them (`notes_busy`). It waits here, the latest one only, and is sent
 * again once the run has ended or the user asks. Until then the page asks
 * before it is left.
 */
export function useWaitingNotesSave(runUnderWay: boolean) {
  const { addNotification, dismissToast } = useNotificationStore();
  const sendRef = useRef<(() => void) | null>(null);
  const heldRef = useRef(false);
  const [waiting, setWaiting] = useState(false);
  useUnsavedNoteWarning(waiting);

  /** A newer save takes over: what waited is part of it. */
  const supersede = useCallback(() => {
    sendRef.current = null;
  }, []);

  /** A save ended some other way, so none waits. */
  const settle = useCallback(() => {
    if (!heldRef.current) return;
    heldRef.current = false;
    sendRef.current = null;
    setWaiting(false);
    dismissToast(NOTICE_ID);
  }, [dismissToast]);

  const hold = (sendAgain: () => Promise<NotesSaveOutcome>): Promise<NotesSaveOutcome> =>
    new Promise((resolve) => {
      sendRef.current = () => {
        sendRef.current = null;
        resolve(sendAgain());
      };
      heldRef.current = true;
      setWaiting(true);
      addNotification({
        id: NOTICE_ID,
        type: "warning",
        persistent: true,
        message:
          "Your change to the notes is not saved yet: the meeting is being processed or its notes are being generated. Nojoin saves it once that has finished.",
        actions: [{ label: "Try again", variant: "primary", onClick: () => sendRef.current?.() }],
      });
    });

  const wasUnderWay = useRef(runUnderWay);
  useEffect(() => {
    if (wasUnderWay.current && !runUnderWay) sendRef.current?.();
    wasUnderWay.current = runUnderWay;
  }, [runUnderWay]);

  // The page was left without the change, so its notice goes too.
  useEffect(() => settle, [settle]);

  return { hold, settle, supersede };
}
