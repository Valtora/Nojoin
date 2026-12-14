import { Eye, EyeOff, Merge, Pencil, Play, Scissors, StickyNote, UserRound, type LucideIcon } from "lucide-react";

/** What a transcript line's ⋯ menu can offer. */
export type LineActionId =
  | "note" | "editText" | "changeSpeaker" | "mergeSpeaker" | "split" | "play" | "toBackground" | "restoreLine";

/** What a line and its view allow. */
export interface LineActionContext {
  view: "live" | "finished";
  /** A note can be added here, and the line has text and a span to put it on. */
  canNote: boolean;
  /** The line's text and speaker can be changed. */
  canEdit: boolean;
  /** A provisional legacy line has no text editor; the settling policy preserves accepted live edits. */
  provisional: boolean;
  /** The recording's audio can be played from the line. */
  canPlay: boolean;
  /** The recording uses word settling, whose live lines take corrections once locked. */
  settlingRequired?: boolean;
  /** Why the edits are unavailable: on a settling line they wait for its lock; a note and Play don't. */
  disabledReason?: string;
  canSplit?: boolean;
  /** The line's live speaker can be merged into another live speaker of the capture. */
  canMerge?: boolean;
  /** The line can be moved to the background or restored: a processed recording the person can edit. */
  canBackground?: boolean;
  /** The line is in the background now, so it offers Restore rather than the move. */
  background?: boolean;
}

export interface LineAction {
  id: LineActionId;
  label: string;
  icon: LucideIcon;
  when: (context: LineActionContext) => boolean;
  disabledReason?: string;
}

/**
 * Every line action, in menu order. Legacy live views offer notes; marked
 * live views also offer corrections, speaker assignment and genuine-word splits.
 * In the finished view, Edit text is the only way
 * into a line's editor (a click on the text selects it), and Change speaker
 * and Play from here repeat the speaker button and the play button, so each
 * also has a keyboard path from one place.
 */
export const LINE_ACTIONS: readonly LineAction[] = [
  {
    id: "note",
    label: "Note on this line",
    icon: StickyNote,
    when: ({ canNote }) => canNote,
  },
  {
    id: "editText",
    label: "Edit text",
    icon: Pencil,
    when: ({ view, canEdit, provisional, settlingRequired }) =>
      canEdit && ((view === "finished" && !provisional) || settlingRequired === true),
  },
  {
    id: "changeSpeaker",
    label: "Change speaker",
    icon: UserRound,
    when: ({ view, canEdit, settlingRequired }) => canEdit && (view === "finished" || settlingRequired === true),
  },
  {
    // The line's whole live speaker, so it does not wait for the line's lock,
    // as naming a live speaker does not.
    id: "mergeSpeaker",
    label: "Merge speaker into...",
    icon: Merge,
    when: ({ view, canMerge }) => view === "live" && canMerge === true,
  },
  {
    id: "split",
    label: "Split line",
    icon: Scissors,
    when: ({ canSplit }) => canSplit === true,
  },
  {
    id: "play",
    label: "Play from here",
    icon: Play,
    when: ({ view, canPlay }) => view === "finished" && canPlay,
  },
  {
    // Noise such as a television: the transcript leaves it out until Show
    // background is on, and notes, chat, search and analytics skip it (#1204).
    id: "toBackground",
    label: "Move to background",
    icon: EyeOff,
    when: ({ view, canBackground, background }) => view === "finished" && canBackground === true && !background,
  },
  {
    id: "restoreLine",
    label: "Restore",
    icon: Eye,
    when: ({ view, canBackground, background }) => view === "finished" && canBackground === true && background === true,
  },
];

/** The actions a line offers, in menu order; empty when it offers none. */
export const lineActionsFor = (context: LineActionContext): LineAction[] =>
  LINE_ACTIONS.filter((action) => action.when(context)).map((action) =>
    action.id !== "play" && action.id !== "note" && action.id !== "mergeSpeaker" && context.disabledReason
      ? { ...action, disabledReason: context.disabledReason } : action,
  );
