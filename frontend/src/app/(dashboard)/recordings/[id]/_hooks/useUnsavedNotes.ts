import { useEffect, useRef, useState } from "react";

import { useStableCallback } from "@/components/transcript/_hooks/useStableCallback";
import { holdPendingNoteWrite } from "@/lib/notes/noteOutboxes";
import { useUnsavedNoteWarning } from "@/lib/notes/useUnsavedNoteWarning";
import type { NotesPutResult, NotesSaveOutcome } from "@/lib/notesSave";
import { useNotificationStore, type NotificationAction } from "@/lib/notificationStore";
import { useSessionStore } from "@/lib/session";

const NOTICE_ID = "notes-not-saved";

/** How long until a save that failed is sent again, doubling to the maximum. */
export const NOTES_RETRY_MS = 5_000;
const MAX_NOTES_RETRY_MS = 60_000;

/** What keeps an edit from being saved: a run, the server or connection, or newer notes. */
type Obstacle = "run" | "failure" | "conflict";

const NOT_SAVED_YET: Record<Exclude<Obstacle, "conflict">, string> = {
  run: "Your change to the notes is not saved yet: the meeting is being processed or its notes are being generated. Keep this page open, and Nojoin saves it once that has finished.",
  failure:
    "Your change to the notes is not saved yet: the server could not save it. Keep this page open, and Nojoin tries again.",
};

const LEFT_BEHIND: Record<Obstacle, string> = {
  run: "The meeting was being processed or its notes were being generated when you left its page.",
  failure: "The server could not save it, and Nojoin stops trying once you leave its page.",
  conflict: "The notes had changed meanwhile, and you left the page before you chose which to keep.",
};

interface Edit {
  notes: string;
  /** The revision the text was edited from, read when it is sent. */
  base: () => string | undefined;
  /** For undo and redo, which put saved text back: what to say when it fails. */
  step?: string;
  underWay: boolean;
  /** Whether it has waited for a run, which may have written new notes. */
  afterRun: boolean;
  obstacle?: Obstacle;
  release: () => void;
  resolve: (outcome: NotesSaveOutcome) => void;
}

interface UnsavedNotesOptions {
  runUnderWay: boolean;
  /** Sends notes to the server once. It never rejects. */
  put: (notes: string, base: () => string | undefined) => Promise<NotesPutResult>;
  /** Shows the notes a conflict was refused for. */
  showTheirs: (result: NotesPutResult & { status: "conflict" }) => void;
}

/**
 * Follows each edit of the notes until it is saved, or the user has its text
 * and knows that it is not. From when an edit is sent, the browser asks before
 * the page closes, and an ended session asks for the password in place.
 *
 * | The edit             | Ends or moves on when                                  |
 * | -------------------- | ------------------------------------------------------ |
 * | on its way           | saved; else it waits, asks for a choice or is refused  |
 * | waits (run, failure) | sent again: the run ends, a sign-in, a timer, the user |
 * | conflict             | the user takes the other notes, or keeps theirs: sent  |
 * | refused for good     | at once: the notice has the reason and the text        |
 * | replaced             | at once: newer text, which includes it, has its place  |
 * | page left            | saved, or a notice has the reason and the text         |
 *
 * Signing out loads another page, after asking, and takes the text with it: it
 * belongs to the account, so nothing is left for the next one.
 */
export function useUnsavedNotes({ runUnderWay, put, showTheirs }: UnsavedNotesOptions) {
  const { addNotification, dismissToast } = useNotificationStore();
  const signInRequired = useSessionStore((state) => state.signInRequired);
  const blocked = runUnderWay || signInRequired;
  // What the page shows as held. A new object for each refusal.
  const [held, setHeld] = useState<{ notes: string; obstacle: Obstacle } | null>(null);
  // The newest typed text not saved yet, or an undo or redo in conflict.
  const newestRef = useRef<Edit | null>(null);
  const noticeRef = useRef<Obstacle | null>(null);
  const retriesRef = useRef(0);
  const leftRef = useRef(false);
  useUnsavedNoteWarning(held !== null);

  const closeNotice = () => {
    if (noticeRef.current !== null) dismissToast(NOTICE_ID);
    noticeRef.current = null;
  };

  const finish = (edit: Edit, outcome: NotesSaveOutcome) => {
    edit.release();
    if (newestRef.current === edit) {
      newestRef.current = null;
      retriesRef.current = 0;
      setHeld(null);
      closeNotice();
    }
    edit.resolve(outcome);
  };

  /** Nothing will send it again: the user gets the reason and the text. */
  const giveBack = (edit: Edit, reason: string) => {
    addNotification({
      type: "warning",
      persistent: true,
      message: `Your last change to a meeting's notes was not saved. ${reason}`,
      actions: [
        {
          label: "Copy the notes",
          variant: "primary",
          onClick: () => void navigator.clipboard?.writeText(edit.notes).catch(() => undefined),
        },
      ],
    });
    finish(edit, { status: "failed" });
  };

  const announce = (obstacle: Obstacle, message: string, actions: NotificationAction[]) => {
    // Once for each reason, so that closing the notice is respected.
    if (noticeRef.current === obstacle) return;
    closeNotice();
    noticeRef.current = obstacle;
    addNotification({
      id: NOTICE_ID,
      type: "warning",
      persistent: true,
      mustChoose: obstacle === "conflict",
      message,
      actions: actions.map((action) => ({
        ...action,
        onClick: () => {
          // The button closes the notice. Refused again, it comes back.
          noticeRef.current = null;
          action.onClick();
        },
      })),
    });
  };

  const send = async (edit: Edit) => {
    edit.underWay = true;
    const result = await put(edit.notes, edit.base);
    edit.underWay = false;
    if (result.status === "saved") {
      finish(edit, { status: "saved", revision: result.revision });
      return;
    }
    if (newestRef.current !== edit) {
      if (!edit.step) {
        finish(edit, { status: "superseded" });
        return;
      }
      if (result.status !== "conflict" || newestRef.current || leftRef.current) {
        addNotification({
          type: "error",
          message: ("message" in result && result.message) || edit.step,
        });
        finish(edit, { status: "failed" });
        return;
      }
      newestRef.current = edit;
    }
    if (result.status === "refused") {
      giveBack(edit, result.message ?? "The server refused it.");
      return;
    }
    edit.base = () => result.base;
    edit.obstacle = result.status;
    edit.afterRun ||= result.status === "run";
    if (leftRef.current) {
      giveBack(edit, LEFT_BEHIND[result.status]);
      return;
    }
    setHeld({ notes: edit.notes, obstacle: result.status });
    if (result.status !== "conflict") {
      announce(result.status, NOT_SAVED_YET[result.status], [
        { label: "Try again", variant: "primary", onClick: () => sendAgain() },
      ]);
      return;
    }
    const choose = (choice: (edit: Edit) => void) => () => {
      const newest = newestRef.current;
      if (newest?.obstacle === "conflict" && !newest.underWay) choice(newest);
    };
    announce(
      "conflict",
      edit.afterRun
        ? "The notes were written again while you were editing, so your last change was not saved."
        : "Someone else changed these notes while you were editing, so your last change was not saved.",
      [
        {
          label: edit.afterRun ? "Show the new notes" : "Show their version",
          variant: "primary",
          onClick: choose((mine) => {
            showTheirs(result);
            finish(mine, { status: "theirs" });
          }),
        },
        {
          label: "Keep mine",
          onClick: choose((mine) => {
            mine.base = () => result.revision;
            void send(mine);
          }),
        },
      ],
    );
  };

  /** Sends what waits. A conflict waits for the user's choice instead. */
  const sendAgain = useStableCallback(() => {
    const edit = newestRef.current;
    if (edit && !edit.underWay && edit.obstacle !== "conflict") void send(edit);
  });

  /** Saves typed text, or with `step` the text an undo or redo puts back. */
  const save = (notes: string, base: Edit["base"], step?: string) =>
    new Promise<NotesSaveOutcome>((resolve) => {
      const replaced = newestRef.current;
      const edit: Edit = {
        notes,
        base,
        step,
        underWay: true,
        afterRun: replaced?.afterRun ?? false,
        release: holdPendingNoteWrite(),
        resolve,
      };
      if (!step) {
        newestRef.current = edit;
        // One on its way ends with its own answer.
        if (replaced && !replaced.underWay) finish(replaced, { status: "superseded" });
      }
      void send(edit);
    });

  // The run this page followed has ended, or the user has signed in again.
  const wasBlockedRef = useRef(blocked);
  useEffect(() => {
    if (wasBlockedRef.current && !blocked) sendAgain();
    wasBlockedRef.current = blocked;
  }, [blocked, sendAgain]);

  // A run the page never saw, or one that ended before it looked, ends without
  // a sign here, and so does whatever kept the server from saving.
  useEffect(() => {
    if (held === null || held.obstacle === "conflict" || blocked) return;
    const delay = Math.min(NOTES_RETRY_MS * 2 ** retriesRef.current, MAX_NOTES_RETRY_MS);
    const timer = setTimeout(() => {
      retriesRef.current += 1;
      sendAgain();
    }, delay);
    return () => clearTimeout(timer);
  }, [held, blocked, sendAgain]);

  const leave = useStableCallback(() => {
    leftRef.current = true;
    closeNotice();
    // The editor sends its last words as it goes, just after this.
    queueMicrotask(() => {
      const edit = newestRef.current;
      // One on its way is given back if it turns out unsaved.
      if (edit?.obstacle && !edit.underWay) giveBack(edit, LEFT_BEHIND[edit.obstacle]);
    });
  });
  useEffect(() => {
    leftRef.current = false;
    return leave;
  }, [leave]);

  /** The notes not saved yet, or null. */
  return { waitingNotes: held?.notes ?? null, save };
}
