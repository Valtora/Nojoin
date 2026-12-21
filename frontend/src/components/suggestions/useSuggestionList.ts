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

export const plural = (count: number, one: string, many: string) =>
  `${count} ${count === 1 ? one : many}`;

export const without = <T,>(record: Record<string, T>, key: string): Record<string, T> => {
  const next = { ...record };
  delete next[key];
  return next;
};

interface Options<List> {
  recordingId: RecordingId;
  /** Suggestions are read and asked for only once the meeting has finished processing. */
  processed: boolean;
  read: (recordingId: RecordingId) => Promise<List>;
  request: (recordingId: RecordingId) => Promise<List>;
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
 * than an error alone.
 */
export function useSuggestionList<Item, List extends SuggestionList<Item>>({
  recordingId,
  processed,
  read,
  request,
  messages,
}: Options<List>) {
  const [state, setState] = useState<List | null>(null);
  const [loading, setLoading] = useState(processed);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [announcement, setAnnouncement] = useState("");
  const loadGeneration = useRef(0);
  const latest = useRef({ read, messages });
  useEffect(() => {
    latest.current = { read, messages };
  });

  const load = useCallback(async () => {
    const generation = ++loadGeneration.current;
    setLoading(true);
    setLoadError(null);
    try {
      const next = await latest.current.read(recordingId);
      if (generation === loadGeneration.current) setState(next);
    } catch (error) {
      if (generation === loadGeneration.current) {
        setLoadError(getErrorMessage(error, latest.current.messages.loadFailed));
      }
    } finally {
      if (generation === loadGeneration.current) setLoading(false);
    }
  }, [recordingId]);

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
          setState(next);
          if (next.status === "completed") {
            setAnnouncement(latest.current.messages.ready(next));
          }
        })
        .catch(() => {});
    }, SUGGESTION_POLL_MS);
    return () => clearInterval(timer);
  }, [generating, recordingId]);

  const generate = async () => {
    setStarting(true);
    setNotice(null);
    try {
      setState(await request(recordingId));
      setAnnouncement(messages.started);
    } catch (error) {
      // Another person's run is under way: show it rather than refuse.
      if (getErrorStatus(error) === 409) await load();
      setNotice(getErrorMessage(error, messages.startFailed));
    } finally {
      setStarting(false);
    }
  };

  return {
    state,
    setState,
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
