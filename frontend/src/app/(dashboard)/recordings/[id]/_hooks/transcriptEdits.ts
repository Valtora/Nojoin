import type { LocalTranscriptState } from "@/lib/transcriptState";
import type { RecordingId, TranscriptEdit } from "@/types";

/** The transcript the page held when it sent an edit, which the reply adds to. */
export interface HeldTranscript {
  recordingId: RecordingId;
  generation: number;
  revision: number;
  revisionAt?: string;
}

/** An edit's reply, with the transcript it adds to. */
export interface TranscriptEditReply {
  held: HeldTranscript | null;
  reply: TranscriptEdit | undefined;
  /**
   * The reply holds all that the edit changed. A speaker change does not: it
   * can also relabel overlapped lines around it, whose revisions stay.
   */
  complete?: boolean;
}

/**
 * The reply when it brings the page's transcript up to date by itself, or null
 * when the transcript has to be read: there was none to add to, it has been
 * replaced since, here or by a database restore, or the server answered with
 * something else.
 */
export const usableEditReply = (
  edit: TranscriptEditReply | undefined,
  shown: LocalTranscriptState | null,
  generation: number,
): TranscriptEdit | null => {
  if (!edit?.held || !edit.reply?.utterances) return null;
  const { recordingId, revision, revisionAt, generation: sentUnder } = edit.held;
  return sentUnder === generation && shown?.recordingId === recordingId && shown.revision >= revision &&
    edit.reply.after_revision_at === revisionAt
    ? edit.reply
    : null;
};

/**
 * Whether a full read answers for an older transcript than the page now shows:
 * an edit's reply, or a newer read, landed while it was on its way. The page has
 * taken that newer transcript's change counter, so with the older lines back on
 * screen no later check would read them again. A lower revision than the page
 * held when it asked is the server's answer, though: a reprocess can leave none.
 */
export const fullReadOvertaken = (
  revision: number,
  heldWhenSent: LocalTranscriptState | null,
  shown: LocalTranscriptState | null,
): boolean => {
  if (!shown || revision >= shown.revision) return false;
  return heldWhenSent?.recordingId !== shown.recordingId || heldWhenSent.revision < shown.revision;
};
