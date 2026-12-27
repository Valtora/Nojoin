import { useState } from "react";
import { lineIsSettling } from "@/lib/transcript/settling";
import type { TranscriptSegment } from "@/types";
import { sameCaptureInterval } from "../transcriptGroups";

/** A rewritten line's first word can move by a little as its timing is refined. */
const SAME_START_SECONDS = 0.5;

type LineKeys = ReadonlyMap<string, string>;
const NO_KEYS: LineKeys = new Map();

/**
 * The keys of `next`'s lines that took over a line of `shown`, by their own id.
 *
 * Until a line locks, each piece of audio can replace it with a line that has
 * a new id and starts where it did. A line keyed by its id would then leave the
 * page every two seconds, and a name being typed on it, its open menu or a
 * selection in it would go too. So the new line keeps the key of the old one.
 */
export function carryLineKeys(
  shown: readonly TranscriptSegment[],
  keys: LineKeys,
  next: readonly TranscriptSegment[],
): LineKeys {
  const nextIds = new Set(next.map((segment) => segment.id));
  const shownIds = new Set(shown.map((segment) => segment.id));
  const gone = shown.filter((segment) => lineIsSettling(segment) && !nextIds.has(segment.id));
  const carried = new Map<string, string>();
  for (const segment of next) {
    if (!segment.id) continue;
    let key = keys.get(segment.id);
    if (key === undefined && !shownIds.has(segment.id)) {
      const at = gone.findIndex((line) => Math.abs(line.start - segment.start) <= SAME_START_SECONDS &&
        sameCaptureInterval(line, segment) && line.source_channel === segment.source_channel);
      const replaced = at < 0 ? undefined : gone.splice(at, 1)[0].id;
      key = replaced && (keys.get(replaced) ?? replaced);
    }
    if (key && !nextIds.has(key)) carried.set(segment.id, key);
  }
  return carried;
}

/** {@link carryLineKeys} from one list of lines to the next, while the view keeps live lines in place. */
export function useLiveLineKeys(segments: readonly TranscriptSegment[], enabled: boolean): LineKeys {
  const [held, setHeld] = useState({ segments, keys: NO_KEYS });
  if (held.segments === segments) return held.keys;
  const keys = enabled ? carryLineKeys(held.segments, held.keys, segments) : NO_KEYS;
  setHeld({ segments, keys });
  return keys;
}
