"use client";

import Link from "next/link";
import { useState } from "react";
import { BookA } from "lucide-react";

import {
  addGlossarySuggestions,
  dismissGlossarySuggestion,
  generateGlossarySuggestions,
  getGlossarySuggestions,
} from "@/lib/api";
import { getErrorMessage } from "@/lib/errors";
import Input from "@/components/ui/Input";
import SuggestionListPanel, {
  type SuggestionListWords,
} from "@/components/suggestions/SuggestionListPanel";
import SuggestionRow, {
  SuggestionMeta,
  type SuggestionRowBusy,
} from "@/components/suggestions/SuggestionRow";
import { changedFields, type SuggestionDrafts } from "@/components/suggestions/useSuggestionDrafts";
import {
  plural,
  useRowFocus,
  useSuggestionList,
  without,
} from "@/components/suggestions/useSuggestionList";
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

// The longest line the server takes for one glossary entry.
const MAX_LINE_LENGTH = 500;

const SETTINGS_HREF = "/settings/transcription#transcription-glossary";

const MESSAGES = {
  loadFailed: "Glossary suggestions could not be loaded.",
  startFailed: "Suggestions could not be started.",
  started: "Reading the transcript for terms.",
  ready: (next: GlossarySuggestions) =>
    next.suggestions.length
      ? `${plural(next.suggestions.length, "suggestion", "suggestions")} ready.`
      : "No new terms found.",
};

const WORDS: SuggestionListWords = {
  notProcessed: "Glossary suggestions are available once processing finishes.",
  loading: "Loading glossary suggestions...",
  intro:
    "Nojoin can read this meeting's transcript for projects, products, acronyms and " +
    "jargon that are not in your glossary yet, and for words the transcript may have " +
    "misheard. It uses your AI provider, so it runs only when you ask. People's names " +
    "are never suggested.",
  start: "Suggest terms",
  running:
    "Reading the transcript for terms. A long meeting on a local model can take a few " +
    "minutes, and you can leave this tab and come back.",
  failed: "Glossary suggestions could not be generated.",
  count: (shown) => plural(shown, "suggestion", "suggestions"),
  allHandled: "You have added or dismissed every suggestion.",
  noneFound: "No new terms found in this meeting.",
};

/**
 * What a glossary line says, for the row: its term and its meaning, without
 * the term again or the mishearing note the row shows on its own. The server
 * writes the line as `Term: meaning`, `Term: meaning; heard as "x"` or
 * `Term: heard as "x"` (glossary_line in backend/utils/glossary_suggestions.py);
 * a line edited by hand splits at its first separator.
 */
export function readGlossaryLine(
  line: string,
  heardAs: string | null = null,
): { term: string; meaning: string | null } {
  const separator = [line.indexOf(":"), line.indexOf("=")]
    .filter((index) => index > 0)
    .sort((a, b) => a - b)[0];
  if (separator === undefined) return { term: line.trim(), meaning: null };
  const term = line.slice(0, separator).trim();
  let meaning = line.slice(separator + 1).trim();
  if (heardAs) {
    const note = `heard as "${heardAs}"`;
    if (meaning === note) meaning = "";
    else if (meaning.endsWith(`; ${note}`)) meaning = meaning.slice(0, -note.length - 2);
  }
  return { term, meaning: meaning || null };
}

/** The field **Edit** opens. */
export interface GlossaryDraft {
  line: string;
}

const keyOf = ({ term }: GlossarySuggestion) => term;

interface GlossarySuggestionsViewProps {
  recordingId: RecordingId;
  /** Suggestions are asked for only once the meeting has finished processing. */
  processed: boolean;
  /** The caller's edits, held by the tab's section so they outlive the tab being closed. */
  drafts: SuggestionDrafts<GlossaryDraft>;
}

/**
 * The meeting page's Glossary tab: terms the AI found in this meeting that are
 * not in the caller's glossary yet. Nothing runs until someone asks, and the
 * list is the meeting's, shared by everyone who can open it; what each person
 * adds or dismisses is their own.
 */
export default function GlossarySuggestionsView({
  recordingId,
  processed,
  drafts,
}: GlossarySuggestionsViewProps) {
  const list = useSuggestionList<GlossarySuggestion, GlossarySuggestions>({
    recordingId,
    processed,
    read: getGlossarySuggestions,
    request: generateGlossarySuggestions,
    keyOf,
    messages: MESSAGES,
  });
  const { state, settle, reloadIfChanged, setNotice, setAnnouncement } = list;
  const [addingAll, setAddingAll] = useState(false);
  const [busy, setBusy] = useState<Record<string, SuggestionRowBusy>>({});
  const [rowErrors, setRowErrors] = useState<Record<string, string>>({});
  const { listRef, headingRef, focusRow } = useRowFocus("[data-suggestion-row]", state);

  const forget = (term: string) => {
    drafts.forget(term);
    setRowErrors((current) => without(current, term));
  };

  const lineToAdd = ({ term, line }: GlossarySuggestion) =>
    drafts.changes(term, { line }).line ?? line;

  const add = async (suggestion: GlossarySuggestion, index: number) => {
    const { term } = suggestion;
    setBusy((current) => ({ ...current, [term]: "add" }));
    setRowErrors((current) => without(current, term));
    setNotice(null);
    try {
      const result = await addGlossarySuggestions(recordingId, [
        { line: lineToAdd(suggestion), term },
      ]);
      forget(term);
      focusRow(index);
      settle(result.state, [term]);
      setAnnouncement(
        result.added.length
          ? `Added ${term} to your glossary.`
          : `${term} is already in your glossary, so it was left as you wrote it.`,
      );
    } catch (error) {
      if (await reloadIfChanged(error, () => focusRow(index))) return;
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
    setNotice(null);
    try {
      const next = await dismissGlossarySuggestion(recordingId, term);
      forget(term);
      focusRow(index);
      settle(next, [term]);
      setAnnouncement(`Dismissed ${term}.`);
    } catch (error) {
      if (await reloadIfChanged(error, () => focusRow(index))) return;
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
        suggestions.map((suggestion) => ({ line: lineToAdd(suggestion), term: suggestion.term })),
      );
      drafts.clear();
      setRowErrors({});
      focusRow(0);
      settle(result.state, suggestions.map(keyOf));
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
      // Focus stays on Add all, which goes with the last row.
      const placeFocus = (next: GlossarySuggestions) => {
        if (!next.suggestions.length) focusRow(0);
      };
      if (await reloadIfChanged(error, placeFocus)) return;
      setNotice(getErrorMessage(error, "The suggestions could not be added."));
    } finally {
      setAddingAll(false);
    }
  };

  const rows = (suggestions: GlossarySuggestion[]) => (
    <ul ref={listRef} className="space-y-1.5" aria-label="Suggested glossary terms">
      {suggestions.map((suggestion, index) => {
        const { term, kind, line, heard_as: heardAs } = suggestion;
        const editing = drafts.editing[term];
        const saved = changedFields({ line }, drafts.saved[term] ?? {}).line;
        const shown = readGlossaryLine(saved ?? line, saved === undefined ? heardAs : null);
        return (
          <SuggestionRow
            key={term}
            editing={editing !== undefined}
            error={rowErrors[term]}
            busy={busy[term]}
            blocked={addingAll}
            labels={{
              add: `Add ${term} to your glossary`,
              edit: `Edit ${term} before adding it`,
              dismiss: `Dismiss ${term}`,
              save: `Save the edit of ${term}`,
              cancel: `Cancel the edit of ${term}`,
            }}
            onAdd={() => void add(suggestion, index)}
            onEdit={() => drafts.start(term)}
            onDismiss={() => void dismiss(term, index)}
            onSave={() => drafts.save(term, { line })}
            onCancel={() => drafts.cancel(term)}
            editor={
              <Input
                fieldSize="sm"
                label={`Glossary entry for ${term}`}
                hint="The line Add writes to your glossary, as Term: meaning."
                value={editing?.line ?? line}
                spellCheck={false}
                maxLength={MAX_LINE_LENGTH}
                onChange={(event) => drafts.change(term, { line: event.target.value })}
              />
            }
          >
            <p className="text-sm">
              <span className="font-semibold text-foreground">{shown.term}</span>{" "}
              <SuggestionMeta
                items={[
                  KIND_LABELS[kind] ?? kind,
                  saved === undefined && heardAs && <>Heard as &ldquo;{heardAs}&rdquo;</>,
                  saved !== undefined && "Edited",
                ]}
              />
            </p>
            {shown.meaning && (
              <p className="text-sm text-contrast-muted">{shown.meaning}</p>
            )}
          </SuggestionRow>
        );
      })}
    </ul>
  );

  return (
    <div className="custom-scrollbar relative h-full overflow-y-auto p-4 pb-clear-floating-4">
      <div className="max-w-3xl">
        <SuggestionListPanel
          title="Glossary suggestions"
          icon={<BookA className="h-4 w-4 shrink-0 text-action-text" aria-hidden="true" />}
          headingRef={headingRef}
          explanation={
            <>
              Terms you add go into your own glossary under{" "}
              <Link
                href={SETTINGS_HREF}
                className="font-medium text-action-text underline underline-offset-2 hover:text-action-text-hover"
              >
                Settings &gt; Transcription &gt; Glossary
              </Link>
              . Everyone this meeting is shared with sees the same suggestions; what you add
              or dismiss is yours alone.
            </>
          }
          processed={processed}
          loading={list.loading}
          loadError={list.loadError}
          onRetryLoad={() => void list.load()}
          list={state}
          starting={list.starting}
          generating={list.generating}
          onGenerate={() => void list.generate()}
          notice={list.notice}
          addingAll={addingAll}
          rowBusy={Object.keys(busy).length > 0}
          onAddAll={(suggestions) => void addAll(suggestions)}
          words={WORDS}
        >
          {rows}
        </SuggestionListPanel>
        <p role="status" aria-live="polite" className="sr-only">
          {list.announcement}
        </p>
      </div>
    </div>
  );
}
