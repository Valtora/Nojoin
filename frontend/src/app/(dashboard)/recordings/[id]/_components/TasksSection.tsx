"use client";

import { ListTodo } from "lucide-react";

import {
  useSuggestionDrafts,
  type SuggestionDrafts,
} from "@/components/suggestions/useSuggestionDrafts";
import TaskSuggestionsView, {
  type TaskDraft,
} from "@/components/taskSuggestions/TaskSuggestionsView";
import { RecordingStatus, type Recording } from "@/types";

import { useRecordingTasks } from "../_hooks/useRecordingTasks";
import RecordingTasks from "./RecordingTasks";

interface TasksSectionProps {
  active: boolean;
  recording: Pick<Recording, "id" | "status">;
}

/**
 * The Tasks tab: the caller's own tasks linked to this meeting, then the
 * tasks the AI suggests from it. It shows on every meeting, in every state,
 * with or without linked tasks, and is the one place on the page for them.
 * Its lists are mounted only while the tab is open, so it reads nothing and
 * polls nothing in the background. Edits of suggestions not added yet are held
 * here, so they survive a look at another tab, and another meeting starts with
 * none.
 */
export default function TasksSection(props: TasksSectionProps) {
  return <TasksPanel key={props.recording.id} {...props} />;
}

function TasksPanel({ active, recording }: TasksSectionProps) {
  const drafts = useSuggestionDrafts<TaskDraft>();
  return (
    <div
      role="tabpanel"
      id="panel-tasks"
      aria-labelledby="tab-tasks"
      className={`absolute inset-0 flex flex-col ${active ? "z-10 visible" : "z-0 invisible"}`}
    >
      {active && <TasksTab recording={recording} drafts={drafts} />}
    </div>
  );
}

interface TasksTabProps extends Pick<TasksSectionProps, "recording"> {
  drafts: SuggestionDrafts<TaskDraft>;
}

function TasksTab({ recording, drafts }: TasksTabProps) {
  const { tasks, loading, failed, retrying, retry, reload, busyTaskId, toggleTask } =
    useRecordingTasks(recording.id);

  return (
    <div className="custom-scrollbar relative h-full overflow-y-auto p-4 pb-clear-floating-4">
      <div className="max-w-3xl space-y-6">
        <section aria-labelledby="linked-tasks-heading" className="space-y-2">
          <div>
            <h3
              id="linked-tasks-heading"
              className="flex items-center gap-2 text-sm font-semibold text-foreground"
            >
              <ListTodo className="h-4 w-4 shrink-0 text-action-text" aria-hidden="true" />
              Your linked tasks
            </h3>
            <p className="mt-0.5 text-xs text-contrast-helper">
              Your own tasks linked to this meeting. Select a title to open it in Tasks.
            </p>
          </div>
          {loading ? (
            <p role="status" className="text-sm text-contrast-helper">
              Loading linked tasks...
            </p>
          ) : (
            <RecordingTasks
              tasks={tasks}
              busyTaskId={busyTaskId}
              onToggle={toggleTask}
              failed={failed}
              retrying={retrying}
              onRetry={retry}
            />
          )}
        </section>
        <TaskSuggestionsView
          recordingId={recording.id}
          processed={recording.status === RecordingStatus.PROCESSED}
          drafts={drafts}
          onAdded={reload}
        />
      </div>
    </div>
  );
}
