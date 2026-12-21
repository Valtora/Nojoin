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
import { useSuggestionDrafts } from "@/components/suggestions/useSuggestionDrafts";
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

interface Draft {
  title: string;
  body: string;
  /** An ISO date, or empty for no deadline. */
  due: string;
}

const draftOf = ({ title, body, due }: TaskSuggestion): Draft => ({ title, body, due: due ?? "" });

interface TaskSuggestionsViewProps {
  recordingId: RecordingId;
  /** Suggestions are asked for only once the meeting has finished processing. */
  processed: boolean;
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
  onAdded,
}: TaskSuggestionsViewProps) {
  const list = useSuggestionList<TaskSuggestion, TaskSuggestions>({
    recordingId,
    processed,
    read: getTaskSuggestions,
    request: generateTaskSuggestions,
    messages: MESSAGES,
  });
  const { state, setState, setNotice, setAnnouncement } = list;
  const original = (key: string) =>
    state?.suggestions.find((suggestion) => suggestion.key === key);
  const drafts = useSuggestionDrafts<Draft>((key, draft) => {
    const suggestion = original(key);
    if (!suggestion) return false;
    const own = draftOf(suggestion);
    return draft.title === own.title && draft.body === own.body && draft.due === own.due;
  });
  const [addingAll, setAddingAll] = useState(false);
  const [busy, setBusy] = useState<Record<string, SuggestionRowBusy>>({});
  const [rowErrors, setRowErrors] = useState<Record<string, string>>({});
  const { listRef, headingRef, focusRow } = useRowFocus("[data-suggestion-row]", state);
  const idPrefix = useId();

  const forget = (key: string) => {
    drafts.forget(key);
    setRowErrors((current) => without(current, key));
  };

  const entryFor = (key: string): TaskSuggestionAddEntry => {
    const draft = drafts.current(key);
    return draft
      ? { key, title: draft.title, body: draft.body, due: draft.due || null }
      : { key };
  };

  const add = async (suggestion: TaskSuggestion, index: number) => {
    const { key, title } = suggestion;
    setBusy((current) => ({ ...current, [key]: "add" }));
    setRowErrors((current) => without(current, key));
    try {
      const result = await addTaskSuggestions(recordingId, [entryFor(key)]);
      forget(key);
      focusRow(index);
      setState(result.state);
      setAnnouncement(
        result.added.length
          ? `Added ${result.added[0].title} to your tasks.`
          : `${title} was already handled, so nothing was added.`,
      );
      if (result.added.length) onAdded?.();
    } catch (error) {
      setRowErrors((current) => ({
        ...current,
        [key]: getErrorMessage(error, `${title} could not be added.`),
      }));
    } finally {
      setBusy((current) => without(current, key));
    }
  };

  const dismiss = async (suggestion: TaskSuggestion, index: number) => {
    const { key, title } = suggestion;
    setBusy((current) => ({ ...current, [key]: "dismiss" }));
    setRowErrors((current) => without(current, key));
    try {
      const next = await dismissTaskSuggestion(recordingId, key);
      forget(key);
      focusRow(index);
      setState(next);
      setAnnouncement(`Dismissed ${title}.`);
    } catch (error) {
      setRowErrors((current) => ({
        ...current,
        [key]: getErrorMessage(error, `${title} could not be dismissed.`),
      }));
    } finally {
      setBusy((current) => without(current, key));
    }
  };

  const addAll = async (suggestions: TaskSuggestion[]) => {
    setAddingAll(true);
    setNotice(null);
    try {
      const result = await addTaskSuggestions(
        recordingId,
        suggestions.map(({ key }) => entryFor(key)),
      );
      drafts.clear();
      setRowErrors({});
      focusRow(0);
      setState(result.state);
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
      setNotice(getErrorMessage(error, "The suggestions could not be added."));
    } finally {
      setAddingAll(false);
    }
  };

  const rows = (suggestions: TaskSuggestion[]) => (
    <ul ref={listRef} className="space-y-1.5" aria-label="Suggested tasks">
      {suggestions.map((suggestion, index) => {
        const { key, title, detail, assignee, due, due_text: dueText } = suggestion;
        const editing = drafts.editing[key];
        const saved = drafts.saved[key];
        const shownTitle = saved?.title ?? title;
        const shownDue = saved ? saved.due || null : due;
        const shownDetail = saved
          ? saved.body.split("\n").find((line) => line.trim()) ?? null
          : detail;
        const fieldId = `${idPrefix}-${index}`;
        return (
          <SuggestionRow
            key={key}
            editing={editing !== undefined}
            error={rowErrors[key]}
            busy={busy[key]}
            blocked={addingAll}
            labels={{
              add: `Add ${title} to your tasks`,
              edit: `Edit ${title} before adding it`,
              dismiss: `Dismiss ${title}`,
              save: `Save the edit of ${title}`,
              cancel: `Cancel the edit of ${title}`,
            }}
            onAdd={() => void add(suggestion, index)}
            onEdit={() => drafts.start(key, draftOf(suggestion))}
            onDismiss={() => void dismiss(suggestion, index)}
            onSave={() => drafts.save(key)}
            onCancel={() => drafts.cancel(key)}
            editor={
              editing && (
                <>
                  <Input
                    fieldSize="sm"
                    label="Title"
                    value={editing.title}
                    autoFocus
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
                      value={editing.body}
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
                      value={editing.due}
                      onChange={(event) => drafts.change(key, { due: event.target.value })}
                    />
                  </div>
                </>
              )
            }
          >
            <p className="text-sm">
              <span className="font-semibold text-foreground">{shownTitle}</span>
            </p>
            <p>
              <SuggestionMeta
                items={[
                  assignee ? `For ${assignee}` : "Unassigned",
                  shownDue &&
                    `Due ${formatDeadline(shownDue)}${!saved && dueText ? ` (${dueText})` : ""}`,
                  !shownDue && !saved && dueText && `The meeting said \u201c${dueText}\u201d`,
                  saved && "Edited",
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
