"use client";

import { startTransition, useEffect, useState } from "react";

/** Enough groups for the first screens, on a tall display too. */
export const FIRST_GROUPS = 20;
/** Groups added at a time: few enough that a slow phone lays them out without a freeze. */
const NEXT_GROUPS = 100;

/**
 * The groups to draw now, from the top: the first screens at once, then the
 * rest in steps the page does while nothing more urgent waits, so a long
 * meeting opens on its first lines and stays responsive while the others
 * arrive.
 *
 * It goes in steps because the browser lays out all of a step's lines in one
 * go, and every line of a long meeting together freezes the page. Leaving the
 * lines off screen without a layout (`content-visibility`) avoids that too, but
 * their heights are then guesses, and a jump far down the transcript misses.
 *
 * Once every group has been drawn, or where `whole` asks for them all, any
 * change draws in full.
 */
export function useDrawnGroups<Group>(
  groups: readonly Group[],
  whole: boolean,
): { drawnGroups: readonly Group[]; allDrawn: boolean } {
  const [count, setCount] = useState(FIRST_GROUPS);
  const reached = whole || (groups.length > 0 && count >= groups.length);
  if (reached && count !== Infinity) setCount(Infinity);
  const allDrawn = count >= groups.length;

  useEffect(() => {
    if (!allDrawn) startTransition(() => setCount((drawn) => drawn + NEXT_GROUPS));
  }, [allDrawn, count]);

  return { drawnGroups: allDrawn ? groups : groups.slice(0, count), allDrawn };
}
