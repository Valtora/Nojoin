import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";

import { getErrorMessage, getErrorStatus } from "@/lib/errors";
import type { RecordingId } from "@/types";

export type SuggestionListStatus = "pending" | "generating" | "completed" | "error";

/** What the Glossary and Tasks tabs' lists have in common. */
export interface SuggestionList<Item> {
  status: SuggestionListStatus;
  error_message: string | null;
  suggestions: Item[];
  total: number;
}

// A run takes seconds on a hosted model and minutes on a long meeting with a
// local one; the analytics tab polls its AI tier at the same pace.
export const SUGGESTION_POLL_MS = 3000;

const CHANGED =
  "The suggestions changed while this tab was open, so nothing was added or dismissed.";
/** Said when the list a tab showed is no longer the meeting's. */
export const LIST_CHANGED = `${CHANGED} This is the current list.`;
export const LIST_CHANGED_NOT_LOADED = `${CHANGED} The current list could not be loaded. Try again.`;

export const plural = (count: number, one: string, many: string) =>
  `${count} ${count === 1 ? one : many}`;

export const without = <T,>(record: Record<string, T>, key: string): Record<string, T> => {
  const next = { ...record };
  delete next[key];
  return next;
};

interface Options<Item, List> {
  recordingId: RecordingId;
  /** Suggestions are read and asked for only once the meeting has finished processing. */
  processed: boolean;
  read: (recordingId: RecordingId) => Promise<List>;
  request: (recordingId: RecordingId) => Promise<List>;
  /** Names a suggestion to the server, across refreshes. */
  keyOf: (suggestion: Item) => string;
  messages: {
    loadFailed: string;
    startFailed: string;
    /** Announced when a run starts. */
    started: string;
    /** Announced when a run finishes, from the list it left. */
    ready: (list: List) => string;
  };
}

/**
 * A meeting's suggestion list as a tab shows it: read once the meeting is
 * processed, asked for on request, and polled while a run holds it. A request
 * refused because another person's run is under way shows that run rather
 * than an error alone, and a choice refused because another person's run
 * replaced the list shows the new list (`reloadIfChanged`).
 *
 * A suggestion the caller handled here stays gone (`settle`): an answer the
 * server wrote before the choice, to a poll or to another row's button, can
 * arrive after it and still list the suggestion.
 */
export function useSuggestionList<Item, List extends SuggestionList<Item>>({
  recordingId,
  processed,
  read,
  request,
  keyOf,
  messages,
}: Options<Item, List>) {
  const [state, setState] = useState<List | null>(null);
  const [loading, setLoading] = useState(processed);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [announcement, setAnnouncement] = useState("");
  const loadGeneration = useRef(0);
  const handled = useRef(new Set<string>());
  const latest = useRef({ read, keyOf, messages });
  useEffect(() => {
    latest.current = { read, keyOf, messages };
  });

  const show = useCallback((next: List) => {
    const suggestions = next.suggestions.filter(
      (suggestion) => !handled.current.has(latest.current.keyOf(suggestion)),
    );
    setState({ ...next, suggestions });
  }, []);

  /** Reads the list and shows it, giving it back, or null when it could not be read. */
  const load = useCallback(
    async (beforeShown?: (next: List) => void): Promise<List | null> => {
      const generation = ++loadGeneration.current;
      setLoading(true);
      setLoadError(null);
      try {
        const next = await latest.current.read(recordingId);
        if (generation === loadGeneration.current) {
          beforeShown?.(next);
          show(next);
        }
        return next;
      } catch (error) {
        if (generation === loadGeneration.current) {
          setLoadError(getErrorMessage(error, latest.current.messages.loadFailed));
        }
        return null;
      } finally {
        if (generation === loadGeneration.current) setLoading(false);
      }
    },
    [recordingId, show],
  );

  useEffect(() => {
    if (!processed) return;
    void load();
    return () => {
      loadGeneration.current += 1;
    };
  }, [load, processed]);

  const generating = state?.status === "generating";

  useEffect(() => {
    if (!generating) return;
    const timer = setInterval(() => {
      void latest.current
        .read(recordingId)
        .then((next) => {
          show(next);
          if (next.status === "completed") {
            setAnnouncement(latest.current.messages.ready(next));
          }
        })
        .catch(() => {});
    }, SUGGESTION_POLL_MS);
    return () => clearInterval(timer);
  }, [generating, recordingId, show]);

  const generate = async () => {
    setStarting(true);
    setNotice(null);
    try {
      const next = await request(recordingId);
      // A new list starts afresh: the server leaves out what the caller handled.
      handled.current.clear();
      show(next);
      setAnnouncement(messages.started);
    } catch (error) {
      // Another person's run is under way: show it rather than refuse.
      if (getErrorStatus(error) === 409) await load();
      setNotice(getErrorMessage(error, messages.startFailed));
    } finally {
      setStarting(false);
    }
  };

  /** Show the list an Add or a Dismiss of these suggestions left. */
  const settle = (next: List, keys: string[]) => {
    keys.forEach((key) => handled.current.add(key));
    show(next);
  };

  /**
   * An Add or a Dismiss refused because the list no longer holds its
   * suggestion, as after another person's Refresh: show the current list and
   * say so, since trying again from the old one can only fail. False for any
   * other failure, which is the caller's to show. `beforeShown` runs just
   * before the new list shows, as to place focus.
   */
  const reloadIfChanged = async (
    error: unknown,
    beforeShown?: (next: List) => void,
  ): Promise<boolean> => {
    if (getErrorStatus(error) !== 409) return false;
    setNotice((await load(beforeShown)) ? LIST_CHANGED : LIST_CHANGED_NOT_LOADED);
    return true;
  };

  return {
    state,
    settle,
    reloadIfChanged,
    loading,
    loadError,
    load,
    starting,
    generating,
    generate,
    notice,
    setNotice,
    announcement,
    setAnnouncement,
  };
}

/**
 * After a row is added or dismissed, keyboard focus moves to the row that
 * took its place, or to the heading once the list is empty. Call `focusRow`
 * with the row's index before the list changes.
 */
export function useRowFocus(rowSelector: string, changed: unknown) {
  const listRef = useRef<HTMLUListElement>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const pending = useRef<number | null>(null);

  // Before paint, so focus never rests on a row that has just gone.
  useLayoutEffect(() => {
    const index = pending.current;
    if (index === null) return;
    pending.current = null;
    const rows = listRef.current?.querySelectorAll<HTMLElement>(rowSelector);
    const target = rows?.length ? rows[Math.min(index, rows.length - 1)] : null;
    (target?.querySelector<HTMLElement>("button") ?? headingRef.current)?.focus();
  }, [changed, rowSelector]);

  const focusRow = useCallback((index: number) => {
    pending.current = index;
  }, []);

  return { listRef, headingRef, focusRow };
}
