import { readFileSync } from "node:fs";
import path from "node:path";

/**
 * The golden marker cases that `backend/tests/test_capture_markers.py` runs
 * against the worker's reading of the same grammar.
 */
interface CaptureMarkerCases {
  lines: { name: string; line: string; id: string | null }[];
  notes: { name: string; notes: string; ids: string[]; without: string }[];
}

export const CAPTURE_MARKER_CASES: CaptureMarkerCases = JSON.parse(
  readFileSync(
    path.resolve(__dirname, "../../../backend/tests/fixtures/capture_marker_cases.json"),
    "utf8",
  ),
);
