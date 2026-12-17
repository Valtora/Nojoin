/**
 * What a reprocess replaces and what it keeps, worded once for every place
 * that offers one: **Reprocess at higher quality**, **Retry processing** and
 * the language notice's **Reprocess in**.
 *
 * A recording that used word settling (the transcript's `settling_required`)
 * keeps its lines, speakers and names when it is queued, and the next pass
 * reconciles them. Any other recording loses its corrections and names when
 * the new transcript is published. Both keep the meeting notes until
 * processing writes new ones (`_reset_generated_recording_state` in the
 * recordings endpoints' helpers.py, and `clear_previous_reprocess_state` in
 * backend/utils/reprocess_publication.py).
 */

/** For a recording that did not use word settling. */
export const REPLACES_WARNING =
  "Reprocessing replaces the current transcript and speakers for this " +
  "recording, so the corrections and speaker names you made are lost. The " +
  "meeting notes stay until processing writes new ones, and any edits to them " +
  "are lost then. Your own notes, tags and documents are kept.";

/** For a recording that used word settling. */
export const SETTLED_WARNING =
  "Reprocessing makes the transcript and speakers for this recording again, " +
  "and keeps the corrections, splits and speaker names you made. The meeting " +
  "notes stay until processing writes new ones, and any edits to them are " +
  "lost then. Your own notes, tags and documents are kept.";

/** The warning for a recording, by whether it used word settling. */
export const reprocessWarning = (settled: boolean): string =>
  settled ? SETTLED_WARNING : REPLACES_WARNING;
