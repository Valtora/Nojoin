"use client";

import { useId, useState } from "react";
import { ListChecks } from "lucide-react";

import {
  addTaskSuggestions,
  dismissTaskSuggestion,
  generateTaskSuggestions,
  getTaskSuggestions,
} from "@/lib/api";
import { cn } from "@/lib/cn";
import { getErrorMessage } from "@/lib/errors";
import Input, { fieldChrome } from "@/components/ui/Input";
import { TextareaBase } from "@/components/ui/nativeBases";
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
  RecordingId,
  TaskSuggestion,
  TaskSuggestionAddEntry,
  TaskSuggestions,
} from "@/types";

// The limits the server holds an added task's title and body to.
const MAX_TITLE_LENGTH = 200;
const MAX_BODY_LENGTH = 2000;
// And the deadlines it takes.
const EARLIEST_DUE = "2000-01-01";
const LATEST_DUE = "2099-12-31";

const MESSAGES = {
  loadFailed: "Task suggestions could not be loaded.",
  startFailed: "Suggestions could not be started.",
  started: "Reading the transcript for action items.",
  ready: (next: TaskSuggestions) =>
    next.suggestions.length
      ? `${plural(next.suggestions.length, "suggestion", "suggestions")} ready.`
      : "No action items found.",
};

const WORDS: SuggestionListWords = {
  notProcessed: "Task suggestions are available once processing finishes.",
  loading: "Loading task suggestions...",
  intro:
    "Nojoin can read this meeting's transcript for the action items it agreed, with " +
    "whom each was for and any deadline it set. It uses your AI provider, so it runs " +
    "only when you ask.",
  start: "Suggest tasks",
  running:
    "Reading the transcript for action items. A long meeting on a local model can take " +
    "a few minutes, and you can leave this tab and come back.",
  failed: "Task suggestions could not be generated.",
  count: (shown) => plural(shown, "suggestion", "suggestions"),
  allHandled: "You have added or dismissed every suggestion.",
  noneFound: "No action items found in this meeting.",
};

/** A deadline the meeting set, an ISO date, as a reader's own calendar shows it. */
export function formatDeadline(due: string): string {
  const [year, month, day] = due.split("-").map(Number);
  return new Date(year, month - 1, day).toLocaleDateString(undefined, {
    weekday: "short",
    day: "numeric",
    month: "short",
    year: "numeric",
  });
}

/** The fields **Edit** opens. */
export interface TaskDraft {
  title: string;
  body: string;
  /** An ISO date, or empty for no deadline. */
  due: string;
}

const draftOf = ({ title, body, due }: TaskSuggestion): TaskDraft => ({
  title,
  body,
  due: due ?? "",
});

const keyOf = ({ key }: TaskSuggestion) => key;

/** A suggestion's name in its controls: with whom it is for, when another has its title. */
const nameIn = (suggestions: TaskSuggestion[], { key, title, assignee }: TaskSuggestion) =>
  assignee && suggestions.some((other) => other.key !== key && other.title === title)
    ? `${title} for ${assignee}`
    : title;

interface TaskSuggestionsViewProps {
  recordingId: RecordingId;
  /** Suggestions are asked for only once the meeting has finished processing. */
  processed: boolean;
  /** The caller's edits, held by the tab's section so they outlive the tab being closed. */
  drafts: SuggestionDrafts<TaskDraft>;
  /** After Add made tasks, so the linked tasks above can show them. */
  onAdded?: () => void;
}

/**
 * The suggestions half of the meeting page's Tasks tab: the action items the
 * AI found in the meeting, each with whom the meeting gave it to and its
 * deadline. Nothing runs until someone asks, and the list is the meeting's,
 * shared by everyone who can open it; what each person adds or dismisses is
 * their own. An added suggestion becomes a task of the caller's own, linked to
 * the meeting.
 */
export default function TaskSuggestionsView({
  recordingId,
  processed,
  drafts,
  onAdded,
}: TaskSuggestionsViewProps) {
  const list = useSuggestionList<TaskSuggestion, TaskSuggestions>({
    recordingId,
    processed,
    read: getTaskSuggestions,
    request: generateTaskSuggestions,
    keyOf,
    messages: MESSAGES,
  });
  const { state, settle, reloadIfChanged, setNotice, setAnnouncement } = list;
  const [addingAll, setAddingAll] = useState(false);
  const [busy, setBusy] = useState<Record<string, SuggestionRowBusy>>({});
  const [rowErrors, setRowErrors] = useState<Record<string, string>>({});
  const { listRef, headingRef, focusRow } = useRowFocus("[data-suggestion-row]", state);
  const idPrefix = useId();

  const forget = (key: string) => {
    drafts.forget(key);
    setRowErrors((current) => without(current, key));
  };

  const entryFor = (suggestion: TaskSuggestion): TaskSuggestionAddEntry => {
    const { due, ...text } = drafts.changes(suggestion.key, draftOf(suggestion));
    return { key: suggestion.key, ...text, ...(due !== undefined && { due: due || null }) };
  };

  const add = async (suggestion: TaskSuggestion, index: number) => {
    const { key, title } = suggestion;
    setBusy((current) => ({ ...current, [key]: "add" }));
    setRowErrors((current) => without(current, key));
    setNotice(null);
    try {
      const result = await addTaskSuggestions(recordingId, [entryFor(suggestion)]);
      forget(key);
      focusRow(index);
      settle(result.state, [key]);
      setAnnouncement(
        result.added.length
          ? `Added ${result.added[0].title} to your tasks.`
          : `${title} was already handled, so nothing was added.`,
      );
      if (result.added.length) onAdded?.();
    } catch (error) {
      if (await reloadIfChanged(error, () => focusRow(index))) return;
      setRowErrors((current) => ({
        ...current,
        [key]: getErrorMessage(error, `${title} could not be added.`),
      }));
    } finally {
      setBusy((current) => without(current, key));
    }
  };

  const dismiss = async ({ key }: TaskSuggestion, name: string, index: number) => {
    setBusy((current) => ({ ...current, [key]: "dismiss" }));
    setRowErrors((current) => without(current, key));
    setNotice(null);
    try {
      const next = await dismissTaskSuggestion(recordingId, key);
      forget(key);
      focusRow(index);
      settle(next, [key]);
      setAnnouncement(`Dismissed ${name}.`);
    } catch (error) {
      if (await reloadIfChanged(error, () => focusRow(index))) return;
      setRowErrors((current) => ({
        ...current,
        [key]: getErrorMessage(error, `${name} could not be dismissed.`),
      }));
    } finally {
      setBusy((current) => without(current, key));
    }
  };

  const addAll = async (suggestions: TaskSuggestion[]) => {
    setAddingAll(true);
    setNotice(null);
    try {
      const result = await addTaskSuggestions(recordingId, suggestions.map(entryFor));
      drafts.clear();
      setRowErrors({});
      focusRow(0);
      settle(result.state, suggestions.map(keyOf));
      setAnnouncement(
        [
          `Added ${plural(result.added.length, "task", "tasks")} to your tasks.`,
          result.already.length
            ? `${plural(result.already.length, "was", "were")} already handled.`
            : "",
        ]
          .filter(Boolean)
          .join(" "),
      );
      if (result.added.length) onAdded?.();
    } catch (error) {
      // Focus stays on Add all, which goes with the last row.
      const placeFocus = (next: TaskSuggestions) => {
        if (!next.suggestions.length) focusRow(0);
      };
      if (await reloadIfChanged(error, placeFocus)) return;
      setNotice(getErrorMessage(error, "The suggestions could not be added."));
    } finally {
      setAddingAll(false);
    }
  };

  const rows = (suggestions: TaskSuggestion[]) => (
    <ul ref={listRef} className="space-y-1.5" aria-label="Suggested tasks">
      {suggestions.map((suggestion, index) => {
        const { key, title, detail, assignee, due, due_text: dueText } = suggestion;
        const name = nameIn(suggestions, suggestion);
        const own = draftOf(suggestion);
        const editing = drafts.editing[key];
        const fields = { ...own, ...editing };
        // Only what an edit changed; the rest is the suggestion's own, which a
        // Refresh may have corrected since.
        const saved = changedFields(own, drafts.saved[key] ?? {});
        const shownDue = saved.due === undefined ? due : saved.due || null;
        const meetingsWords = saved.due === undefined ? dueText : null;
        const shownDetail =
          saved.body === undefined
            ? detail
            : (saved.body.split("\n").find((line) => line.trim()) ?? null);
        const fieldId = `${idPrefix}-${index}`;
        return (
          <SuggestionRow
            key={key}
            editing={editing !== undefined}
            error={rowErrors[key]}
            busy={busy[key]}
            blocked={addingAll}
            labels={{
              add: `Add ${name} to your tasks`,
              edit: `Edit ${name} before adding it`,
              dismiss: `Dismiss ${name}`,
              save: `Save the edit of ${name}`,
              cancel: `Cancel the edit of ${name}`,
            }}
            onAdd={() => void add(suggestion, index)}
            onEdit={() => drafts.start(key)}
            onDismiss={() => void dismiss(suggestion, name, index)}
            onSave={() => drafts.save(key, own)}
            onCancel={() => drafts.cancel(key)}
            editor={
              editing && (
                <>
                  <Input
                    fieldSize="sm"
                    label="Title"
                    value={fields.title}
                    maxLength={MAX_TITLE_LENGTH}
                    onChange={(event) => drafts.change(key, { title: event.target.value })}
                  />
                  <div>
                    <label
                      htmlFor={`${fieldId}-body`}
                      className="mb-1.5 block text-sm font-medium text-contrast-muted"
                    >
                      Details
                    </label>
                    <TextareaBase
                      id={`${fieldId}-body`}
                      value={fields.body}
                      rows={3}
                      maxLength={MAX_BODY_LENGTH}
                      onChange={(event) => drafts.change(key, { body: event.target.value })}
                      className={cn(fieldChrome("sm", false), "h-auto py-2")}
                    />
                  </div>
                  <div className="max-w-56">
                    <Input
                      fieldSize="sm"
                      type="date"
                      label="Deadline"
                      hint="Empty for none. Due at 5 PM in your time zone."
                      min={EARLIEST_DUE}
                      max={LATEST_DUE}
                      value={fields.due}
                      onChange={(event) => drafts.change(key, { due: event.target.value })}
                    />
                  </div>
                </>
              )
            }
          >
            <p className="text-sm">
              <span className="font-semibold text-foreground">{saved.title ?? title}</span>
            </p>
            <p>
              <SuggestionMeta
                items={[
                  assignee ? `For ${assignee}` : "Unassigned",
                  shownDue &&
                    `Due ${formatDeadline(shownDue)}${meetingsWords ? ` (${meetingsWords})` : ""}`,
                  !shownDue && meetingsWords && `The meeting said \u201c${meetingsWords}\u201d`,
                  Object.keys(saved).length > 0 && "Edited",
                ]}
              />
            </p>
            {shownDetail && <p className="text-sm text-contrast-muted">{shownDetail}</p>}
          </SuggestionRow>
        );
      })}
    </ul>
  );

  return (
    <div>
      <SuggestionListPanel
        title="Suggested tasks"
        icon={<ListChecks className="h-4 w-4 shrink-0 text-action-text" aria-hidden="true" />}
        headingRef={headingRef}
        explanation="A task you add is your own, linked to this meeting. Everyone this meeting is shared with sees the same suggestions; what you add or dismiss is yours alone."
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
  );
}
