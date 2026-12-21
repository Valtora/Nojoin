"use client";

import Link from "next/link";
import { useCallback, useEffect, useRef, useState, type KeyboardEvent } from "react";
import { BookA, Loader2, RefreshCw, Sparkles } from "lucide-react";

import {
  addGlossarySuggestions,
  dismissGlossarySuggestion,
  generateGlossarySuggestions,
  getGlossarySuggestions,
} from "@/lib/api";
import { getErrorMessage, getErrorStatus } from "@/lib/errors";
import { Badge } from "@/components/ui/Badge";
import Button from "@/components/ui/Button";
import Input from "@/components/ui/Input";
import { TOUCH_TARGET_HEIGHT } from "@/components/ui/touchTarget";
import type {
  GlossarySuggestion,
  GlossarySuggestionKind,
  GlossarySuggestions,
  RecordingId,
} from "@/types";

const KIND_LABELS: Record<GlossarySuggestionKind, string> = {
  project: "Project",
  product: "Product",
  acronym: "Acronym",
  jargon: "Jargon",
};

// A run takes seconds on a hosted model and minutes on a long meeting with a
// local one; the analytics tab polls its AI tier at the same pace.
const POLL_MS = 3000;

const SETTINGS_HREF = "/settings/transcription#transcription-glossary";

interface GlossarySuggestionsViewProps {
  recordingId: RecordingId;
  /** Suggestions are asked for only once the meeting has finished processing. */
  processed: boolean;
}

type RowBusy = "add" | "dismiss";

const plural = (count: number, one: string, many: string) =>
  `${count} ${count === 1 ? one : many}`;

const without = <T,>(record: Record<string, T>, key: string): Record<string, T> => {
  const next = { ...record };
  delete next[key];
  return next;
};

/**
 * The meeting page's Glossary tab: terms the AI found in this meeting that are
 * not in the caller's glossary yet. Nothing runs until someone asks, and the
 * list is the meeting's, shared by everyone who can open it; what each person
 * adds or dismisses is their own.
 */
export default function GlossarySuggestionsView({
  recordingId,
  processed,
}: GlossarySuggestionsViewProps) {
  const [state, setState] = useState<GlossarySuggestions | null>(null);
  const [loading, setLoading] = useState(processed);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);
  const [addingAll, setAddingAll] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [announcement, setAnnouncement] = useState("");
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState<Record<string, RowBusy>>({});
  const [rowErrors, setRowErrors] = useState<Record<string, string>>({});
  const listRef = useRef<HTMLUListElement>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const focusRow = useRef<number | null>(null);
  const loadGeneration = useRef(0);

  const load = useCallback(async () => {
    const generation = ++loadGeneration.current;
    setLoading(true);
    setLoadError(null);
    try {
      const next = await getGlossarySuggestions(recordingId);
      if (generation === loadGeneration.current) setState(next);
    } catch (error) {
      if (generation === loadGeneration.current) {
        setLoadError(getErrorMessage(error, "Glossary suggestions could not be loaded."));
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
      void getGlossarySuggestions(recordingId)
        .then((next) => {
          setState(next);
          if (next.status === "completed") {
            setAnnouncement(
              next.suggestions.length
                ? `${plural(next.suggestions.length, "suggestion", "suggestions")} ready.`
                : "No new terms found.",
            );
          }
        })
        .catch(() => {});
    }, POLL_MS);
    return () => clearInterval(timer);
  }, [generating, recordingId]);

  // After a row is added or dismissed, keyboard focus moves to the row that
  // took its place, or to the heading once the list is empty.
  useEffect(() => {
    const index = focusRow.current;
    if (index === null) return;
    focusRow.current = null;
    const rows = listRef.current?.querySelectorAll<HTMLElement>("[data-glossary-row]");
    const target = rows?.length ? rows[Math.min(index, rows.length - 1)] : null;
    (target?.querySelector<HTMLElement>("button") ?? headingRef.current)?.focus();
  }, [state]);

  const generate = async () => {
    setStarting(true);
    setNotice(null);
    try {
      setState(await generateGlossarySuggestions(recordingId));
      setAnnouncement("Reading the transcript for terms.");
    } catch (error) {
      // Another person's run is under way: show it rather than refuse.
      if (getErrorStatus(error) === 409) await load();
      setNotice(getErrorMessage(error, "Suggestions could not be started."));
    } finally {
      setStarting(false);
    }
  };

  const forget = (term: string) => {
    setDrafts((current) => without(current, term));
    setRowErrors((current) => without(current, term));
  };

  const add = async (suggestion: GlossarySuggestion, index: number) => {
    const { term } = suggestion;
    const line = drafts[term] ?? suggestion.line;
    setBusy((current) => ({ ...current, [term]: "add" }));
    setRowErrors((current) => without(current, term));
    try {
      const result = await addGlossarySuggestions(recordingId, [{ line, term }]);
      forget(term);
      focusRow.current = index;
      setState(result.state);
      setAnnouncement(
        result.added.length
          ? `Added ${term} to your glossary.`
          : `${term} is already in your glossary, so it was left as you wrote it.`,
      );
    } catch (error) {
      setRowErrors((current) => ({
        ...current,
        [term]: getErrorMessage(error, `${term} could not be added.`),
      }));
    } finally {
      setBusy((current) => without(current, term));
    }
  };

  const dismiss = async (term: string, index: number) => {
    setBusy((current) => ({ ...current, [term]: "dismiss" }));
    setRowErrors((current) => without(current, term));
    try {
      const next = await dismissGlossarySuggestion(recordingId, term);
      forget(term);
      focusRow.current = index;
      setState(next);
      setAnnouncement(`Dismissed ${term}.`);
    } catch (error) {
      setRowErrors((current) => ({
        ...current,
        [term]: getErrorMessage(error, `${term} could not be dismissed.`),
      }));
    } finally {
      setBusy((current) => without(current, term));
    }
  };

  const addAll = async (suggestions: GlossarySuggestion[]) => {
    setAddingAll(true);
    setNotice(null);
    try {
      const result = await addGlossarySuggestions(
        recordingId,
        suggestions.map(({ term, line }) => ({ line: drafts[term] ?? line, term })),
      );
      setDrafts({});
      setRowErrors({});
      focusRow.current = 0;
      setState(result.state);
      setAnnouncement(
        [
          `Added ${plural(result.added.length, "term", "terms")} to your glossary.`,
          result.already.length
            ? `${plural(result.already.length, "was", "were")} already in it and left as written.`
            : "",
        ]
          .filter(Boolean)
          .join(" "),
      );
    } catch (error) {
      setNotice(getErrorMessage(error, "The suggestions could not be added."));
    } finally {
      setAddingAll(false);
    }
  };

  const onDraftKeyDown = (
    event: KeyboardEvent<HTMLInputElement>,
    suggestion: GlossarySuggestion,
    index: number,
  ) => {
    if (event.key === "Enter") {
      event.preventDefault();
      void add(suggestion, index);
    } else if (event.key === "Escape") {
      event.preventDefault();
      forget(suggestion.term);
    }
  };

  const body = () => {
    if (!processed) {
      return (
        <p className="text-sm text-contrast-helper">
          Glossary suggestions are available once processing finishes.
        </p>
      );
    }
    if (loading && !state) {
      return (
        <p role="status" className="text-sm text-contrast-helper">
          Loading glossary suggestions...
        </p>
      );
    }
    if (loadError && !state) {
      return (
        <div className="flex flex-col items-start gap-2">
          <p role="alert" className="text-sm text-contrast-helper">
            {loadError}
          </p>
          <Button size="sm" onClick={() => void load()} className={TOUCH_TARGET_HEIGHT}>
            Try again
          </Button>
        </div>
      );
    }
    if (!state) return null;

    const { suggestions, total, status } = state;
    const neverRun = status === "pending" && total === 0;

    return (
      <div className="space-y-4">
        {neverRun && !generating && (
          <div className="flex flex-col items-start gap-3">
            <p className="text-sm text-contrast-helper">
              Nojoin can read this meeting&apos;s transcript for projects, products,
              acronyms and jargon that are not in your glossary yet, and for words the
              transcript may have misheard. It uses your AI provider, so it runs only
              when you ask. People&apos;s names are never suggested.
            </p>
            <Button
              variant="primary"
              size="sm"
              loading={starting}
              iconLeft={<Sparkles className="h-3.5 w-3.5" aria-hidden="true" />}
              onClick={() => void generate()}
              className={TOUCH_TARGET_HEIGHT}
            >
              Suggest terms
            </Button>
          </div>
        )}

        {generating && (
          <p role="status" className="flex items-start gap-2 text-sm text-contrast-helper">
            <Loader2
              className="mt-0.5 h-4 w-4 shrink-0 animate-spin text-action-text"
              aria-hidden="true"
            />
            Reading the transcript for terms. A long meeting on a local model can take a
            few minutes, and you can leave this tab and come back.
          </p>
        )}

        {status === "error" && !generating && (
          <div
            role="alert"
            className="rounded-surface-subtle border border-status-danger-border bg-status-danger-bg px-3 py-2 text-sm text-status-danger-fg"
          >
            {state.error_message || "Glossary suggestions could not be generated."}
          </div>
        )}

        {notice && (
          <p
            role="alert"
            className="rounded-surface-subtle border border-status-warning-border bg-status-warning-bg px-3 py-2 text-sm text-status-warning-fg"
          >
            {notice}
          </p>
        )}

        {!neverRun && (
          <div className="flex flex-wrap items-center gap-2">
            <p className="mr-auto text-sm text-contrast-helper">
              {suggestions.length
                ? plural(suggestions.length, "suggestion", "suggestions")
                : total
                  ? "You have added or dismissed every suggestion."
                  : status === "completed"
                    ? "No new terms found in this meeting."
                    : ""}
            </p>
            {suggestions.length > 0 && (
              <Button
                variant="primary"
                size="sm"
                loading={addingAll}
                disabled={Object.keys(busy).length > 0}
                onClick={() => void addAll(suggestions)}
                className={TOUCH_TARGET_HEIGHT}
              >
                Add all
              </Button>
            )}
            <Button
              size="sm"
              loading={starting || generating}
              iconLeft={<RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />}
              onClick={() => void generate()}
              className={TOUCH_TARGET_HEIGHT}
            >
              {status === "error" && total === 0 ? "Try again" : "Refresh"}
            </Button>
          </div>
        )}

        {suggestions.length > 0 && (
          <ul ref={listRef} className="space-y-2" aria-label="Suggested glossary terms">
            {suggestions.map((suggestion, index) => {
              const { term, kind, line, heard_as: heardAs } = suggestion;
              const draft = drafts[term];
              const editing = draft !== undefined;
              const rowBusy = busy[term];
              const error = rowErrors[term];
              return (
                <li
                  key={term}
                  data-glossary-row
                  data-ui-fill="inset"
                  data-ui="surface"
                  data-ui-surface="inset"
                  className="rounded-surface-subtle bg-surface-inset px-3 py-3"
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-semibold text-foreground">{term}</span>
                    <Badge size="sm">{KIND_LABELS[kind] ?? kind}</Badge>
                    {heardAs && (
                      <Badge size="sm" tone="info">
                        Mishearing
                      </Badge>
                    )}
                  </div>
                  {editing ? (
                    <div className="mt-2">
                      <Input
                        fieldSize="sm"
                        label={`Glossary entry for ${term}`}
                        value={draft}
                        autoFocus
                        spellCheck={false}
                        maxLength={500}
                        error={error}
                        onChange={(event) =>
                          setDrafts((current) => ({ ...current, [term]: event.target.value }))
                        }
                        onKeyDown={(event) => onDraftKeyDown(event, suggestion, index)}
                        className="font-mono"
                      />
                    </div>
                  ) : (
                    <p className="mt-1 break-words font-mono text-xs text-contrast-muted">
                      {line}
                    </p>
                  )}
                  {heardAs && !editing && (
                    <p className="mt-1 text-xs text-contrast-helper">
                      The transcript has &ldquo;{heardAs}&rdquo;.
                    </p>
                  )}
                  {error && !editing && (
                    <p role="alert" className="mt-1 text-xs text-danger-text">
                      {error}
                    </p>
                  )}
                  <div className="mt-2 flex flex-wrap gap-2">
                    <Button
                      variant="primary"
                      size="sm"
                      loading={rowBusy === "add"}
                      disabled={addingAll || rowBusy === "dismiss"}
                      aria-label={`Add ${term} to your glossary`}
                      onClick={() => void add(suggestion, index)}
                      className={TOUCH_TARGET_HEIGHT}
                    >
                      Add
                    </Button>
                    {editing ? (
                      <Button
                        size="sm"
                        aria-label={`Cancel the edit of ${term}`}
                        onClick={() => forget(term)}
                        className={TOUCH_TARGET_HEIGHT}
                      >
                        Cancel
                      </Button>
                    ) : (
                      <Button
                        size="sm"
                        aria-label={`Edit ${term} before adding it`}
                        disabled={addingAll || Boolean(rowBusy)}
                        onClick={() => setDrafts((current) => ({ ...current, [term]: line }))}
                        className={TOUCH_TARGET_HEIGHT}
                      >
                        Edit
                      </Button>
                    )}
                    <Button
                      variant="ghost"
                      size="sm"
                      loading={rowBusy === "dismiss"}
                      disabled={addingAll || rowBusy === "add"}
                      aria-label={`Dismiss ${term}`}
                      onClick={() => void dismiss(term, index)}
                      className={TOUCH_TARGET_HEIGHT}
                    >
                      Dismiss
                    </Button>
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </div>
    );
  };

  return (
    <div className="custom-scrollbar relative h-full overflow-y-auto p-4 pb-clear-floating-4">
      <div className="max-w-3xl space-y-4">
        <div>
          <h3
            ref={headingRef}
            tabIndex={-1}
            className="flex items-center gap-2 text-sm font-semibold text-foreground focus-visible:outline-2 focus-visible:outline-focus-ring"
          >
            <BookA className="h-4 w-4 shrink-0 text-action-text" aria-hidden="true" />
            Glossary suggestions
          </h3>
          <p className="mt-0.5 text-xs text-contrast-helper">
            Terms you add go into your own glossary, under{" "}
            <Link
              href={SETTINGS_HREF}
              className="font-medium text-action-text underline underline-offset-2 hover:text-action-text-hover"
            >
              Settings &gt; Transcription &gt; Glossary
            </Link>
            , where notes and Meeting Edge read them. Everyone this meeting is shared with
            sees the same suggestions; what you add or dismiss is yours alone.
          </p>
        </div>
        {body()}
        <p role="status" aria-live="polite" className="sr-only">
          {announcement}
        </p>
      </div>
    </div>
  );
}
