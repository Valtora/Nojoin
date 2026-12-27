import { expect, it } from "vitest";
import type { TranscriptSegment } from "@/types";
import { carryLineKeys } from "./useLiveLineKeys";

const line = (id: string, start: number, locked: boolean): TranscriptSegment => ({
  id, start, end: start + 2, text: id, speaker: "SPEAKER_00", settling_required: true, provisional: true, locked,
});

it.each([
  ["the line that rewrites one still settling", false, [["next", "held"]]],
  ["no part of a locked line that was split", true, []],
])("passes a line's key to %s", (_case, locked, carried) => {
  const keys = carryLineKeys([line("held", 0, locked)], new Map(), [line("next", 0, false), line("after", 2, false)]);
  expect([...keys]).toEqual(carried);
});
