import { useEffect, useRef, useState } from "react";

import { useStableCallback } from "@/components/transcript/_hooks/useStableCallback";
import { holdPendingNoteWrite } from "@/lib/notes/noteOutboxes";
import { useUnsavedNoteWarning } from "@/lib/notes/useUnsavedNoteWarning";
import type { NotesPutResult, NotesSaveOutcome, UnsavedNotes } from "@/lib/notesSave";
import { useNotificationStore } from "@/lib/notificationStore";
import { useSessionStore } from "@/lib/session";

const NOTICE_ID = "notes-not-saved";

/** How long until a save that failed is sent again, doubling to the maximum. */
export const NOTES_RETRY_MS = 5_000;
const MAX_NOTES_RETRY_MS = 60_000;

/** What keeps an edit from being saved: a run, the server or connection, or newer notes. */
type Obstacle = "run" | "failure" | "conflict";

const NOT_SAVED_YET: Record<Obstacle, string> = {
  run: "Your change to the notes is not saved yet: the meeting is being processed or its notes are being generated. Keep this page open, and Nojoin saves it once that has finished.",
  failure:
    "Your change to the notes is not saved yet: the server could not save it. Keep this page open, and Nojoin tries again.",
  conflict: "The notes changed while you were editing, so your last change was not saved.",
};

const LEFT_BEHIND: Record<Obstacle, string> = {
  run: "The meeting was being processed or its notes were being generated when you left its page.",
  failure: "The server could not save it, and Nojoin stops trying once you leave its page.",
  conflict: "The notes had changed meanwhile, and you left the page before you chose which to keep.",
};

type Conflict = NotesPutResult & { status: "conflict" };

interface Edit extends UnsavedNotes {
  /** For undo and redo, which put saved text back: what to say when it fails. */
  step?: string;
  underWay: boolean;
  obstacle?: Obstacle;
  /** The notes it was last refused for, as a conflict. */
  theirs?: Conflict;
  /** Lets the page go: it asks before it closes, and stays through an ended session. */
  release: () => void;
  resolve: (outcome: NotesSaveOutcome) => void;
}

interface UnsavedNotesOptions {
  runUnderWay: boolean;
  /** Sends notes to the server once. It never rejects. */
  put: (notes: string, base: () => string | undefined) => Promise<NotesPutResult>;
  /** Shows the notes a conflict was refused for. */
  showTheirs: (conflict: Conflict) => void;
}

/**
 * Follows each edit of the notes until it is saved, or the user has its text
 * and knows that it is not. From when an edit is sent until then, the browser
 * asks before the page closes, and an ended session asks for the password in
 * place.
 *
 * | The edit             | Ends or moves on when                                  |
 * | -------------------- | ------------------------------------------------------ |
 * | on its way           | saved; else it waits, asks for a choice or is refused  |
 * | waits (run, failure) | sent again: the run ends, a sign-in, a timer, the user |
 * | conflict             | the user takes the other notes, or keeps theirs: sent  |
 * | refused for good     | at once: the notice has the reason and the text        |
 * | replaced             | at once: newer text, which includes it, has its place  |
 * | editor opens again   | goes on: the new editor takes it up (``NotesView``)    |
 * | session ends         | goes on: it waits until its account signs in, in place |
 * | page left            | saved, or a notice has the reason and the text         |
 * | given back           | the user copies the text, or closes the notice         |
 *
 * Signing out loads another page, after asking, and takes the text with it: it
 * belongs to the account, so nothing is left for the next one.
 */
export function useUnsavedNotes({ runUnderWay, put, showTheirs }: UnsavedNotesOptions) {
  const { addNotification, dismissToast } = useNotificationStore();
  const signInRequired = useSessionStore((state) => state.signInRequired);
  const blocked = runUnderWay || signInRequired;
  // The newest typed text not saved yet, or an undo or redo in conflict: at
  // once, and for the page to draw, with a new object for each refusal.
  const newestRef = useRef<Edit | null>(null);
  const [newest, setNewest] = useState<{ edit: Edit; obstacle?: Obstacle } | null>(null);
  const held = newest?.obstacle !== undefined;
  const noticeRef = useRef<Obstacle | null>(null);
  const retriesRef = useRef(0);
  const leftRef = useRef(false);
  useUnsavedNoteWarning(held);

  const closeNotice = () => {
    if (noticeRef.current !== null) dismissToast(NOTICE_ID);
    noticeRef.current = null;
  };

  const show = (edit: Edit | null) => {
    newestRef.current = edit;
    setNewest(edit && { edit, obstacle: edit.obstacle });
  };

  const end = (edit: Edit, outcome: NotesSaveOutcome) => {
    if (newestRef.current === edit) {
      show(null);
      retriesRef.current = 0;
      closeNotice();
    }
    edit.resolve(outcome);
  };

  const finish = (edit: Edit, outcome: NotesSaveOutcome) => {
    edit.release();
    end(edit, outcome);
  };

  /**
   * Nothing will send it again: the user gets the reason and the text. The
   * notice has the only copy, so it holds the page until it is done with.
   */
  const giveBack = (edit: Edit, reason: string) => {
    const copy = async () => {
      try {
        await navigator.clipboard.writeText(edit.notes);
      } catch {
        addNotification({
          type: "error",
          message: "The notes could not be copied. Let this site use the clipboard, then try again.",
        });
        return;
      }
      edit.release();
      dismissToast(notice);
    };
    const notice = addNotification({
      type: "warning",
      persistent: true,
      message: `Your last change to a meeting's notes was not saved. ${reason}`,
      actions: [
        { label: "Copy the notes", variant: "primary", dismisses: false, onClick: () => void copy() },
      ],
      onClose: edit.release,
    });
    end(edit, { status: "failed" });
  };

  const announce = (obstacle: Obstacle) => {
    // Once for each reason, so that closing the notice is respected.
    if (noticeRef.current === obstacle) return;
    closeNotice();
    noticeRef.current = obstacle;
    const button = (label: string, act: () => void) => ({
      label,
      onClick: () => {
        // The button closes the notice. Refused again, it comes back.
        noticeRef.current = null;
        act();
      },
    });
    // Newer text on its way at that moment is asked about again if refused.
    const choice = (choose: (edit: Edit, theirs: Conflict) => void) => () => {
      const edit = newestRef.current;
      if (edit?.theirs && !edit.underWay) choose(edit, edit.theirs);
    };
    const [first, ...others] =
      obstacle === "conflict"
        ? [
            button("Show the new notes", choice((edit, theirs) => {
              showTheirs(theirs);
              finish(edit, { status: "theirs" });
            })),
            button("Keep mine", choice((edit, theirs) => {
              edit.base = () => theirs.revision;
              void send(edit);
            })),
          ]
        : [button("Try again", () => sendAgain())];
    addNotification({
      id: NOTICE_ID,
      type: "warning",
      persistent: true,
      mustChoose: obstacle === "conflict",
      message: NOT_SAVED_YET[obstacle],
      actions: [{ ...first, variant: "primary" }, ...others],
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
    }
    if (result.status === "refused") {
      giveBack(edit, result.message ?? "The server refused it.");
      return;
    }
    edit.base = () => result.base;
    edit.obstacle = result.status;
    edit.theirs = result.status === "conflict" ? result : undefined;
    if (leftRef.current) {
      giveBack(edit, LEFT_BEHIND[result.status]);
      return;
    }
    show(edit);
    announce(result.status);
  };

  /** Sends what waits. A conflict waits for the user's choice instead. */
  const sendAgain = useStableCallback(() => {
    const edit = newestRef.current;
    if (edit && !edit.underWay && edit.obstacle !== "conflict") void send(edit);
  });

  /** Saves typed text, or with `step` the text an undo or redo puts back. */
  const save = (notes: string, base: Edit["base"], step?: string): Promise<NotesSaveOutcome> => {
    const replaced = newestRef.current;
    let resolve: Edit["resolve"] = () => undefined;
    const ended = new Promise<NotesSaveOutcome>((done) => {
      resolve = done;
    });
    const edit: Edit = { notes, base, ended, step, underWay: true, release: holdPendingNoteWrite(), resolve };
    if (!step) {
      // Typed on from text that may have learnt since which notes it goes over.
      // An undo is not typed on unless the editor took it up, base included.
      if (replaced && !replaced.underWay && !replaced.step) edit.base = replaced.base;
      // The page goes on holding: this text is not saved either.
      edit.obstacle = replaced?.obstacle;
      show(edit);
      // One on its way ends with its own answer.
      if (replaced && !replaced.underWay) finish(replaced, { status: "superseded" });
    }
    void send(edit);
    return ended;
  };

  // The run this page followed has ended, or the user has signed in again.
  const wasBlockedRef = useRef(blocked);
  useEffect(() => {
    if (wasBlockedRef.current && !blocked) sendAgain();
    wasBlockedRef.current = blocked;
  }, [blocked, sendAgain]);

  // A run the page never saw, or one that ended before it looked, ends without
  // a sign here, and so does whatever kept the server from saving.
  useEffect(() => {
    if (!newest?.obstacle || newest.obstacle === "conflict" || blocked) return;
    const delay = Math.min(NOTES_RETRY_MS * 2 ** retriesRef.current, MAX_NOTES_RETRY_MS);
    const timer = setTimeout(() => {
      retriesRef.current += 1;
      sendAgain();
    }, delay);
    return () => clearTimeout(timer);
  }, [newest, blocked, sendAgain]);

  const leave = useStableCallback(() => {
    leftRef.current = true;
    closeNotice();
    // One on its way, as the editor's last words are, is given back if it
    // turns out unsaved.
    const edit = newestRef.current;
    if (edit?.obstacle && !edit.underWay) giveBack(edit, LEFT_BEHIND[edit.obstacle]);
  });
  useEffect(() => {
    leftRef.current = false;
    return leave;
  }, [leave]);

  return {
    /** The newest text not saved yet, or null. */
    unsavedNotes: newest?.edit ?? null,
    /** Whether saving it has been refused. */
    notesHeld: held,
    save,
  };
}
