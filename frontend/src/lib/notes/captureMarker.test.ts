import { describe, expect, it } from "vitest";

import { CAPTURE_MARKER_CASES } from "@/test/captureMarkerCases";

import { captureMarker, captureMarkerId, withoutCaptureMarkers } from "./captureMarker";

describe("capture marker", () => {
  it.each(CAPTURE_MARKER_CASES.lines)("$name", ({ line, id }) => {
    expect(captureMarkerId(line)).toBe(id);
  });

  it.each(CAPTURE_MARKER_CASES.notes)("finds the markers in: $name", ({ notes, ids }) => {
    const found = notes.split("\n").map(captureMarkerId).filter((id) => id !== null);
    expect(found).toEqual(ids);
  });

  it("reads back what it writes", () => {
    const id = "7b0f2c1e-4a53-4d6f-9d0b-2f6f5f6a1c3d";
    expect(captureMarkerId(captureMarker(id))).toBe(id);
  });

  it("leaves marker lines out of text shown without images", () => {
    const marker = captureMarker("7b0f2c1e-4a53-4d6f-9d0b-2f6f5f6a1c3d");

    expect(withoutCaptureMarkers(`Here it is:\n${marker}\nand ${marker} in words.`)).toBe(
      `Here it is:\nand ${marker} in words.`,
    );
  });
});
