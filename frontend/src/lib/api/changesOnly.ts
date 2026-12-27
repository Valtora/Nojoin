/**
 * Asks an edit for the lines that changed rather than the whole transcript:
 * all of them since `heldRevision`, or the edit's own without one. A transcript
 * from before lines had ids has none to list and still answers in full, so a
 * caller checks for `utterances`.
 */
export const changesOnly = (heldRevision?: number) => ({
  params: {
    changes_only: true,
    ...(heldRevision !== undefined ? { after_revision: heldRevision } : {}),
  },
});
