/**
 * The marker that says where an image capture sits in a meeting's notes: a
 * line of its own, `[[capture:<id>]]`, whose id is the timeline note's. The
 * worker writes it and `backend/utils/capture_markers.py` documents it; both
 * readings are held to `backend/tests/fixtures/capture_marker_cases.json`.
 */
const MARKER_LINE =
  /^[ \t]*\\?\[\\?\[capture:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\\?\]\\?\][ \t\r]*$/;

export const captureMarker = (noteId: string): string => `[[capture:${noteId}]]`;

/** The note id of the marker this line is, or null for any other line. */
export const captureMarkerId = (line: string): string | null =>
  MARKER_LINE.exec(line)?.[1] ?? null;

/** Text without its marker lines, for a view that cannot show the image. */
export const withoutCaptureMarkers = (text: string): string =>
  text.includes("capture:")
    ? text.split("\n").filter((line) => captureMarkerId(line) === null).join("\n")
    : text;
