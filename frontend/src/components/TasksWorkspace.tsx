"use client";

import { ButtonBase, InputBase, TextareaBase } from '@/components/ui/nativeBases';
import { SurfaceBase } from '@/components/ui/SurfaceBase';
import Link from "next/link";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  Archive,
  ArchiveRestore,
  Calendar,
  Check,
  Clock,
  FileAudio,
  Loader2,
  Pencil,
  Plus,
  RotateCcw,
  Trash2,
  X,
} from "lucide-react";

import Workspace from "./Workspace";
import ActiveTagFilters from "./ActiveTagFilters";
import { useNavigationStore } from "@/lib/store";
import {
  createUserTask,
  deleteUserTask,
  getTags,
  getUserTasks,
  updateUserTask,
} from "@/lib/api";
import { getColorByKey } from "@/lib/constants";
import { useNotificationStore } from "@/lib/notificationStore";
import { parseServerTimestamp } from "@/lib/serverTimestamp";
import { formatTimeZoneLocale } from "@/lib/timezone";
import { useUserTimeZone } from "@/lib/useUserTimeZone";
import type { Tag, UserTask } from "@/types";
import TaskDeadlineModal from "./ui/TaskDeadlineModal";
import TaskRecordingPicker, { type TaskRecordingChoice } from "./TaskRecordingPicker";
import { loadingButtonProps } from "@/components/ui/loadingButton";
import Button from "@/components/ui/Button";
import RecordingAttentionBadge from "./RecordingAttentionBadge";

type TaskView = "open" | "completed" | "archived";

interface TaskDraft {
  title: string;
  body: string;
  dueAt: string;
  tagIds: number[];
  recordings: TaskRecordingChoice[];
}

const EMPTY_DRAFT: TaskDraft = {
  title: "",
  body: "",
  dueAt: "",
  tagIds: [],
  recordings: [],
};

function getErrorMessage(error: unknown, fallback: string): string {
  if (
    typeof error === "object" &&
    error !== null &&
    "response" in error &&
    typeof error.response === "object" &&
    error.response !== null &&
    "data" in error.response &&
    typeof error.response.data === "object" &&
    error.response.data !== null &&
    "detail" in error.response.data &&
    typeof error.response.data.detail === "string"
  ) {
    return error.response.data.detail;
  }

  return fallback;
}

function formatTaskDate(value: string | null | undefined, timeZone: string): string | null {
  const date = parseServerTimestamp(value);
  if (!date) {
    return null;
  }

  return formatTimeZoneLocale(date, timeZone, "dateTime", {
    dateStyle: "medium",
    timeStyle: "short",
  });
}

function getTaskTagIds(task: UserTask): number[] {
  return task.tags?.map((tag) => tag.id) ?? [];
}

function getTaskRecordings(task: UserTask): TaskRecordingChoice[] {
  return task.linked_recordings ?? [];
}

function sortTasks(tasks: UserTask[]): UserTask[] {
  return [...tasks].sort((left, right) => {
    const leftArchive = left.archived_at ? new Date(left.archived_at).getTime() : 0;
    const rightArchive = right.archived_at ? new Date(right.archived_at).getTime() : 0;
    if (leftArchive || rightArchive) {
      return rightArchive - leftArchive;
    }

    const leftDue = left.due_at ? new Date(left.due_at).getTime() : Number.MAX_SAFE_INTEGER;
    const rightDue = right.due_at ? new Date(right.due_at).getTime() : Number.MAX_SAFE_INTEGER;
    if (leftDue !== rightDue) {
      return leftDue - rightDue;
    }

    return new Date(right.created_at).getTime() - new Date(left.created_at).getTime();
  });
}

/**
 * Why a linked task is missing from the list: the selected tags leave it out,
 * or it is gone. With no tags selected the list holds every task, so only a
 * filtered list needs asking. A failed check says nothing.
 */
async function linkedTaskNotice(
  taskId: number,
  tagIds: number[],
): Promise<"filtered" | "missing" | null> {
  if (tagIds.length === 0) return "missing";
  try {
    const everyTask = await getUserTasks("all");
    return everyTask.some((task) => task.id === taskId) ? "filtered" : "missing";
  } catch {
    return null;
  }
}

function TagSelector({
  tags,
  selectedIds,
  onChange,
}: {
  tags: Tag[];
  selectedIds: number[];
  onChange: (ids: number[]) => void;
}) {
  const selected = new Set(selectedIds);

  if (tags.length === 0) {
    return (
      <p className="rounded-2xl border border-dashed border-control-border px-4 py-3 text-sm text-contrast-helper">
        No tags yet. Create tags from the sidebar to reuse them on tasks and recordings.
      </p>
    );
  }

  return (
    <div className="flex flex-wrap gap-2">
      {tags.map((tag) => {
        const color = getColorByKey(tag.color);
        const isSelected = selected.has(tag.id);

        return (
          <ButtonBase
            key={tag.id}
            type="button"
            onClick={() => {
              onChange(
                isSelected
                  ? selectedIds.filter((id) => id !== tag.id)
                  : [...selectedIds, tag.id],
              );
            }}
            className={`inline-flex items-center gap-2 rounded-pill border px-3 py-1.5 text-xs font-semibold transition-colors ${
              isSelected
                ? `${color.bg} ${color.border} ${color.text}`
                : "border-surface-border bg-surface-card text-contrast-helper hover:border-action-border hover:text-action-text"
            }`}
          >
            <span className={`h-2 w-2 rounded-full ${color.dot}`} />
            {tag.name}
          </ButtonBase>
        );
      })}
    </div>
  );
}

function DeadlinePickerButton({
  value,
  timeZone,
  onClick,
}: {
  value: string;
  timeZone: string;
  onClick: () => void;
}) {
  const formatted = formatTaskDate(value, timeZone);

  return (
    <div className="flex items-center gap-3">
      <ButtonBase
        data-ui-fill="card"
        data-ui-hover="action-tint"
        data-ui-border="full" chrome="action"
        type="button"
        onClick={onClick}
        className="inline-flex h-11 w-11 shrink-0 items-center justify-center rounded-2xl border border-action-border bg-surface-card text-action-text outline-none transition-colors hover:border-action-border hover:bg-action-tint hover:text-action-text-hover focus:border-action focus:ring-2 focus:ring-action"
        aria-label={formatted ? `Edit deadline, ${formatted}` : "Set deadline"}
        title={formatted ? `Edit deadline: ${formatted}` : "Set deadline"}
      >
        <Calendar className="block h-4 w-4 shrink-0" />
      </ButtonBase>
      {formatted && (
        <span className="min-w-0 truncate text-sm font-semibold text-contrast-muted">
          {formatted}
        </span>
      )}
    </div>
  );
}

export default function TasksWorkspace({ initialTaskId }: { initialTaskId?: number }) {
  const timeZone = useUserTimeZone();
  const [tasks, setTasks] = useState<UserTask[]>([]);
  const [tags, setTags] = useState<Tag[]>([]);
  const [view, setView] = useState<TaskView>("open");
  const [loading, setLoading] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [busyTaskId, setBusyTaskId] = useState<number | null>(null);
  const [isCreateOpen, setIsCreateOpen] = useState(false);
  const [draft, setDraft] = useState<TaskDraft>(EMPTY_DRAFT);
  const [editingTaskId, setEditingTaskId] = useState<number | null>(null);
  const [editDraft, setEditDraft] = useState<TaskDraft>(EMPTY_DRAFT);
  const [deadlineTarget, setDeadlineTarget] = useState<"create" | "edit" | null>(
    null,
  );
  const addNotification = useNotificationStore((state) => state.addNotification);
  const selectedTagIds = useNavigationStore((state) => state.selectedTagIds);
  const toggleTagFilter = useNavigationStore((state) => state.toggleTagFilter);
  const clearTagFilters = useNavigationStore((state) => state.clearTagFilters);
  const viewPickedForTaskId = useRef<number | undefined>(undefined);
  // Why a linked task is not in the list, until it is first shown.
  const [linkNotice, setLinkNotice] = useState<"filtered" | "missing" | null>(null);
  // The linked task, once the list has shown it.
  const [linkedTaskId, setLinkedTaskId] = useState<number | undefined>(undefined);
  const scrolledToTaskId = useRef<number | undefined>(undefined);

  useEffect(() => {
    let cancelled = false;
    // A tag edit elsewhere reloads quietly: the list stays up, and on failure
    // it keeps what it last showed.
    const loadTasks = async (quiet: boolean) => {
      if (!quiet) setLoading(true);
      try {
        const taskData = await getUserTasks("all", { tagIds: selectedTagIds });
        if (!cancelled) {
          const target = taskData.find((task) => task.id === initialTaskId);
          setTasks(sortTasks(taskData));
          // Only a linked task picks the view, once; otherwise keep any view chosen
          // while loading, and don't override the view when tag filters reload.
          if (target && viewPickedForTaskId.current !== initialTaskId) {
            viewPickedForTaskId.current = initialTaskId;
            setView(target.archived_at ? "archived" : target.completed_at ? "completed" : "open");
            setLinkedTaskId(initialTaskId);
            setLinkNotice(null);
          } else if (!target && initialTaskId !== undefined && viewPickedForTaskId.current !== initialTaskId) {
            const notice = await linkedTaskNotice(initialTaskId, selectedTagIds);
            if (!cancelled) setLinkNotice(notice);
          }
        }
      } catch (error: unknown) {
        if (!cancelled) {
          if (!quiet) setTasks([]);
          addNotification({
            type: "error",
            message: getErrorMessage(error, "Failed to load tasks."),
          });
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    };
    void loadTasks(false);
    const handleTagsUpdated = () => {
      void loadTasks(true);
      getTags()
        .then(setTags)
        .catch((error: unknown) => {
          addNotification({
            type: "error",
            message: getErrorMessage(error, "Failed to refresh tags."),
          });
        });
    };
    window.addEventListener("tags-updated", handleTagsUpdated);
    return () => {
      cancelled = true;
      window.removeEventListener("tags-updated", handleTagsUpdated);
    };
  }, [addNotification, initialTaskId, selectedTagIds]);

  useEffect(() => {
    let cancelled = false;

    const load = async () => {
      try {
        const tagData = await getTags();
        if (!cancelled) {
          setTags(tagData);
        }
      } catch (error: unknown) {
        if (!cancelled) {
          addNotification({
            type: "error",
            message: getErrorMessage(error, "Failed to load tags."),
          });
        }
      }
    };

    void load();

    return () => {
      cancelled = true;
    };
  }, [addNotification]);

  const taskGroups = useMemo(() => {
    const open = tasks.filter((task) => !task.archived_at && !task.completed_at);
    const completed = tasks.filter((task) => !task.archived_at && task.completed_at);
    const archived = tasks.filter((task) => task.archived_at);
    return { open, completed, archived };
  }, [tasks]);

  const visibleTasks = taskGroups[view];
  const linkedTaskVisible = !loading && visibleTasks.some((task) => task.id === linkedTaskId);

  // A linked task is scrolled to and given focus once it first shows, as a
  // link to a heading would be, and stays highlighted (#973).
  useEffect(() => {
    if (!linkedTaskVisible || linkedTaskId === undefined || scrolledToTaskId.current === linkedTaskId) return;
    scrolledToTaskId.current = linkedTaskId;
    const card = document.getElementById(`task-${linkedTaskId}`);
    card?.scrollIntoView({ block: "center" });
    card?.focus({ preventScroll: true });
  }, [linkedTaskVisible, linkedTaskId]);

  const upsertTask = (updatedTask: UserTask) => {
    setTasks((currentTasks) =>
      sortTasks(
        currentTasks.map((task) =>
          task.id === updatedTask.id ? updatedTask : task,
        ),
      ),
    );
  };

  const handleCreateTask = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();

    const trimmedTitle = draft.title.trim();
    if (!trimmedTitle) {
      addNotification({ type: "error", message: "Enter a task title." });
      return;
    }

    setSubmitting(true);
    try {
      const createdTask = await createUserTask({
        title: trimmedTitle,
        body: draft.body.trim() || null,
        due_at: draft.dueAt ? new Date(draft.dueAt).toISOString() : null,
        tag_ids: draft.tagIds,
        recording_ids: draft.recordings.map((recording) => recording.id),
      });
      setTasks((currentTasks) => sortTasks([...currentTasks, createdTask]));
      setDraft(EMPTY_DRAFT);
      setIsCreateOpen(false);
      addNotification({ type: "success", message: "Task created." });
    } catch (error: unknown) {
      addNotification({
        type: "error",
        message: getErrorMessage(error, "Failed to create task."),
      });
    } finally {
      setSubmitting(false);
    }
  };

  const handleTaskUpdate = async (
    task: UserTask,
    payload: Parameters<typeof updateUserTask>[1],
    successMessage: string,
  ) => {
    setBusyTaskId(task.id);
    try {
      const updatedTask = await updateUserTask(task.id, payload);
      upsertTask(updatedTask);
      addNotification({ type: "success", message: successMessage });
    } catch (error: unknown) {
      addNotification({
        type: "error",
        message: getErrorMessage(error, "Failed to update task."),
      });
    } finally {
      setBusyTaskId(null);
    }
  };

  const handleDeleteTask = async (task: UserTask) => {
    setBusyTaskId(task.id);
    try {
      await deleteUserTask(task.id);
      setTasks((currentTasks) =>
        currentTasks.filter((currentTask) => currentTask.id !== task.id),
      );
      addNotification({ type: "success", message: "Task deleted." });
    } catch (error: unknown) {
      addNotification({
        type: "error",
        message: getErrorMessage(error, "Failed to delete task."),
      });
    } finally {
      setBusyTaskId(null);
    }
  };

  const beginEdit = (task: UserTask) => {
    setEditingTaskId(task.id);
    setEditDraft({
      title: task.title,
      body: task.body ?? "",
      dueAt: task.due_at ?? "",
      tagIds: getTaskTagIds(task),
      recordings: getTaskRecordings(task),
    });
  };

  const cancelEdit = () => {
    setEditingTaskId(null);
    setEditDraft(EMPTY_DRAFT);
  };

  const saveEdit = async (task: UserTask) => {
    const title = editDraft.title.trim();
    if (!title) {
      addNotification({ type: "error", message: "Enter a task title." });
      return;
    }

    await handleTaskUpdate(
      task,
      {
        title,
        body: editDraft.body.trim() || null,
        due_at: editDraft.dueAt ? new Date(editDraft.dueAt).toISOString() : null,
        tag_ids: editDraft.tagIds,
        recording_ids: editDraft.recordings.map((recording) => recording.id),
      },
      "Task updated.",
    );
    cancelEdit();
  };

  const deadlineModalValue =
    deadlineTarget === "create"
      ? draft.dueAt
        ? new Date(draft.dueAt)
        : null
      : deadlineTarget === "edit"
        ? editDraft.dueAt
          ? new Date(editDraft.dueAt)
          : null
        : null;

  const deadlineModalTitle =
    deadlineTarget === "create"
      ? draft.title || "New task"
      : editDraft.title || "Task";

  const handleSaveDeadline = (date: Date | null): boolean => {
    const nextValue = date ? date.toISOString() : "";
    if (deadlineTarget === "create") {
      setDraft((current) => ({ ...current, dueAt: nextValue }));
      return true;
    }

    if (deadlineTarget === "edit") {
      setEditDraft((current) => ({ ...current, dueAt: nextValue }));
      return true;
    }

    return false;
  };

  return (
    <Workspace
      contentClassName="workspace-shell workspace-shell-wide"
      paddingClassName="workspace-pad-y"
    >
      <SurfaceBase data-ui-fill="card" data-ui-border="full" as="section" kind="card" className="density-surface density-surface-lg border border-surface-border bg-surface-card shadow-card">
        <div className="flex flex-col gap-5 lg:flex-row lg:items-end lg:justify-between">
          <div>
            <h1 className="density-heading-page text-4xl font-semibold tracking-tight text-foreground">
              Manage Tasks
            </h1>
            <p className="density-body-copy mt-3 max-w-2xl text-sm leading-6 text-contrast-helper">
              Capture follow-ups, add shared recording tags, archive stale work, and restore archived tasks when they become relevant again.
            </p>
          </div>

          {/* The container is scoped to below lg deliberately: at lg this div
              becomes a content-sized flex item, and inline-size containment
              would collapse it. With no query container at lg the @min falls
              back to the viewport, which is always past the threshold there. */}
          <div className="max-lg:@container flex flex-col gap-3 sm:flex-row sm:items-center">
            <div data-ui-fill="inset" data-ui-border="full" data-ui="surface" data-ui-surface="inset" className="grid gap-2 @min-[23rem]:grid-cols-3 rounded-2xl border border-surface-border bg-surface-inset p-1">
              {(["open", "completed", "archived"] as TaskView[]).map((item) => (
                <ButtonBase
                  key={item}
                  type="button"
                  onClick={() => setView(item)}
                  className={`rounded-xl px-4 py-2 text-sm font-semibold capitalize transition-colors ${
                    view === item
                      ? "bg-surface-card text-action-text shadow-card"
                      : "text-contrast-helper hover:text-foreground"
                  }`}
                >
                  {item}
                </ButtonBase>
              ))}
            </div>
            {!isCreateOpen && (
              <ButtonBase
                data-ui-fill="action"
                data-ui-hover="action-hover" chrome="action"
                type="button"
                onClick={() => setIsCreateOpen(true)}
                className="density-control-lg inline-flex h-[var(--control-height-lg)] items-center justify-center gap-2 whitespace-nowrap rounded-2xl bg-action px-5 text-sm font-semibold text-action-on transition-colors hover:bg-action-hover"
              >
                <Plus className="h-4 w-4" />
                Create Task
              </ButtonBase>
            )}
          </div>
        </div>

        <p className="mt-4 text-sm text-contrast-helper">
          Select tags in the navigation to show tasks matching any selected tag.
        </p>
        <ActiveTagFilters
          tags={tags}
          selectedTagIds={selectedTagIds}
          toggleTagFilter={toggleTagFilter}
          clearTagFilters={clearTagFilters}
        />

        {isCreateOpen && (
          // grid-cols-1 is minmax(0, 1fr). Below lg the form is one column, and
          // without it the column would widen to the longest recording name in
          // the picker, which the picker truncates instead (#1001).
          <form
            onSubmit={handleCreateTask}
            className="density-surface-subtle mt-8 grid grid-cols-1 items-stretch gap-4 border border-action-border bg-action-tint p-4 lg:grid-cols-[minmax(0,1fr)_minmax(16rem,0.42fr)]"
          >
            <div className="flex flex-col gap-3">
              <InputBase
                data-ui-fill="card"
                data-ui-border="full"
                value={draft.title}
                onChange={(event) =>
                  setDraft((current) => ({ ...current, title: event.target.value }))
                }
                placeholder="Task title"
                className="h-12 w-full rounded-2xl border border-action-border bg-surface-card px-4 text-sm font-semibold text-foreground outline-none transition-colors placeholder:text-contrast-icon-muted focus:border-action focus:ring-2 focus:ring-action"
              />
              <TextareaBase
                data-ui-fill="card"
                data-ui-border="full"
                value={draft.body}
                onChange={(event) =>
                  setDraft((current) => ({ ...current, body: event.target.value }))
                }
                placeholder="Add context, notes, or acceptance criteria"
                className="min-h-48 flex-1 resize-none rounded-2xl border border-action-border bg-surface-card px-4 py-3 text-sm text-foreground outline-none transition-colors placeholder:text-contrast-icon-muted focus:border-action focus:ring-2 focus:ring-action"
              />
            </div>

            <div className="flex flex-col gap-4">
              <DeadlinePickerButton
                value={draft.dueAt}
                timeZone={timeZone}
                onClick={() => setDeadlineTarget("create")}
              />
              <TagSelector
                tags={tags}
                selectedIds={draft.tagIds}
                onChange={(tagIds) =>
                  setDraft((current) => ({ ...current, tagIds }))
                }
              />
              <TaskRecordingPicker
                selected={draft.recordings}
                timeZone={timeZone}
                onChange={(recordings) =>
                  setDraft((current) => ({ ...current, recordings }))
                }
              />
              <div className="mt-auto flex gap-2">
                <ButtonBase
                  data-ui-fill="card"
                  data-ui-border="full" chrome="action"
                  type="button"
                  onClick={() => {
                    setDraft(EMPTY_DRAFT);
                    setIsCreateOpen(false);
                  }}
                  disabled={submitting}
                  className="inline-flex items-center justify-center rounded-2xl border border-surface-border bg-surface-card px-4 py-3 text-sm font-semibold text-contrast-muted transition-colors hover:border-control-border disabled:cursor-not-allowed disabled:opacity-60"
                  aria-label="Cancel task creation"
                >
                  <X className="h-4 w-4" />
                </ButtonBase>
                <ButtonBase
                  data-ui-fill="action"
                  data-ui-hover="action-hover" chrome="action"
                  type="submit"
                  {...loadingButtonProps(submitting)}
                  className="inline-flex flex-1 items-center justify-center gap-2 rounded-2xl bg-action px-4 py-3 text-sm font-semibold text-action-on transition-colors hover:bg-action-hover disabled:cursor-not-allowed disabled:opacity-60 aria-disabled:cursor-not-allowed aria-disabled:opacity-60"
                >
                  {submitting ? (
                    <Loader2 className="h-4 w-4 animate-spin" />
                  ) : (
                    <Plus className="h-4 w-4" />
                  )}
                  Add task
                </ButtonBase>
              </div>
            </div>
          </form>
        )}
      </SurfaceBase>

      {/* grid-cols-1 for the reason the create form gives: a long word in a
          task title would otherwise widen every card past a phone screen. */}
      <section className="grid grid-cols-1 gap-4">
        {!loading && linkNotice && (
          <SurfaceBase data-ui-fill="card" data-ui-border="full" kind="card" role="status"
            className="density-surface-subtle flex flex-wrap items-center justify-between gap-3 border border-status-info-border bg-surface-card p-4 text-sm text-foreground shadow-card">
            {linkNotice === "filtered"
              ? "The task you opened does not match the selected tags."
              : "The task you opened could not be found."}
            {linkNotice === "filtered" && (
              <Button size="sm" onClick={clearTagFilters}>Clear tag filters</Button>
            )}
          </SurfaceBase>
        )}
        {loading ? (
          <SurfaceBase data-ui-fill="card" data-ui-border="full" kind="card" className="density-surface-subtle border border-surface-border bg-surface-card p-6 text-sm text-contrast-helper shadow-card">
            <Loader2 className="mr-2 inline h-4 w-4 animate-spin" />
            Loading tasks...
          </SurfaceBase>
        ) : visibleTasks.length === 0 ? (
          <SurfaceBase data-ui-fill="card" data-ui-border="full" kind="card" className="density-surface-subtle border border-dashed border-control-border bg-surface-card p-8 text-center text-sm text-contrast-helper">
            {selectedTagIds.length > 0
              ? `No ${view} tasks match the selected tags.`
              : `No ${view} tasks.`}
          </SurfaceBase>
        ) : (
          visibleTasks.map((task) => {
            const isEditing = editingTaskId === task.id;
            const isBusy = busyTaskId === task.id;
            const isLinked = linkedTaskId === task.id;
            const dueLabel = formatTaskDate(task.due_at, timeZone);
            const archivedLabel = formatTaskDate(task.archived_at, timeZone);

            return (
              <SurfaceBase
                data-ui-fill="card"
                data-ui-border="full" as="article" kind="card"
                key={task.id}
                id={`task-${task.id}`}
                tabIndex={isLinked ? -1 : undefined}
                aria-current={isLinked || undefined}
                className={`density-surface-subtle border bg-surface-card p-5 shadow-card ${
                  isLinked ? "border-action outline-none ring-2 ring-action" : "border-surface-border"
                }`}
              >
                {isEditing ? (
                  // grid-cols-1 for the reason the create form gives.
                  <div className="grid grid-cols-1 gap-4 lg:grid-cols-[minmax(0,1fr)_minmax(17rem,0.45fr)]">
                    <div className="space-y-3">
                      <InputBase
                        data-ui-fill="card"
                        data-ui-border="full"
                        value={editDraft.title}
                        onChange={(event) =>
                          setEditDraft((current) => ({
                            ...current,
                            title: event.target.value,
                          }))
                        }
                        className="h-11 w-full rounded-2xl border border-action-border bg-surface-card px-4 text-sm font-semibold text-foreground outline-none focus:border-action focus:ring-2 focus:ring-action"
                      />
                      <TextareaBase
                        data-ui-fill="card"
                        data-ui-border="full"
                        value={editDraft.body}
                        onChange={(event) =>
                          setEditDraft((current) => ({
                            ...current,
                            body: event.target.value,
                          }))
                        }
                        rows={4}
                        className="w-full resize-none rounded-2xl border border-action-border bg-surface-card px-4 py-3 text-sm text-foreground outline-none focus:border-action focus:ring-2 focus:ring-action"
                      />
                    </div>
                    <div className="space-y-4">
                      <DeadlinePickerButton
                        value={editDraft.dueAt}
                        timeZone={timeZone}
                        onClick={() => setDeadlineTarget("edit")}
                      />
                      <TagSelector
                        tags={tags}
                        selectedIds={editDraft.tagIds}
                        onChange={(tagIds) =>
                          setEditDraft((current) => ({ ...current, tagIds }))
                        }
                      />
                      <TaskRecordingPicker
                        selected={editDraft.recordings}
                        timeZone={timeZone}
                        onChange={(recordings) =>
                          setEditDraft((current) => ({
                            ...current,
                            recordings,
                          }))
                        }
                      />
                      <div className="flex gap-2">
                        <ButtonBase
                          data-ui-fill="action"
                          data-ui-hover="action-hover" chrome="action"
                          type="button"
                          {...loadingButtonProps(isBusy, undefined, () => void saveEdit(task))}
                          className="inline-flex flex-1 items-center justify-center gap-2 rounded-2xl bg-action px-4 py-2.5 text-sm font-semibold text-action-on hover:bg-action-hover disabled:opacity-60 aria-disabled:opacity-60"
                        >
                          {isBusy && <Loader2 className="h-4 w-4 animate-spin" />}
                          Save
                        </ButtonBase>
                        <ButtonBase
                          data-ui-border="full" chrome="action"
                          type="button"
                          onClick={cancelEdit}
                          className="inline-flex items-center justify-center rounded-2xl border border-surface-border px-4 py-2.5 text-sm font-semibold text-contrast-muted hover:border-control-border"
                        >
                          <X className="h-4 w-4" />
                        </ButtonBase>
                      </div>
                    </div>
                  </div>
                ) : (
                  <div className="flex flex-col gap-5 lg:flex-row lg:items-start lg:justify-between">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <h2 className="min-w-0 break-words text-lg font-semibold text-foreground">
                          {task.title}
                        </h2>
                        {task.completed_at && !task.archived_at && (
                          <span className="rounded-pill border border-status-success-border bg-status-success-bg px-2.5 py-1 text-xs font-semibold text-status-success-fg">
                            Completed
                          </span>
                        )}
                        {task.archived_at && (
                          <span className="rounded-pill border border-status-warning-border bg-status-warning-bg px-2.5 py-1 text-xs font-semibold text-status-warning-fg">
                            Archived
                          </span>
                        )}
                      </div>

                      {task.body && (
                        <p className="mt-3 whitespace-pre-wrap break-words text-sm leading-6 text-contrast-helper">
                          {task.body}
                        </p>
                      )}

                      <div className="mt-4 flex flex-wrap items-center gap-2">
                        {dueLabel && (
                          <span className="inline-flex items-center gap-2 rounded-pill border border-surface-border bg-surface-inset px-3 py-1 text-xs font-semibold text-contrast-muted">
                            <Clock className="h-3.5 w-3.5" />
                            {dueLabel}
                          </span>
                        )}
                        {archivedLabel && (
                          <span className="inline-flex items-center gap-2 rounded-pill border border-status-warning-border bg-status-warning-bg px-3 py-1 text-xs font-semibold text-status-warning-fg">
                            <Archive className="h-3.5 w-3.5" />
                            {archivedLabel}
                          </span>
                        )}
                        {task.tags?.map((tag) => {
                          const color = getColorByKey(tag.color);
                          return (
                            <span
                              key={tag.id}
                              className={`inline-flex items-center gap-2 rounded-pill border px-3 py-1 text-xs font-semibold ${color.bg} ${color.border} ${color.text}`}
                            >
                              <span className={`h-2 w-2 rounded-full ${color.dot}`} />
                              {tag.name}
                            </span>
                          );
                        })}
                        {task.linked_recordings?.map((recording) =>
                          recording.can_open === false ? (
                            // No longer shared with you: the name it had then,
                            // and nothing to open (issue #1093).
                            <span
                              key={recording.id}
                              className="inline-flex flex-wrap items-center gap-2 rounded-pill border border-surface-border bg-surface-inset px-3 py-1 text-xs font-semibold text-contrast-muted"
                            >
                              <FileAudio className="h-3.5 w-3.5" />
                              {recording.name}
                              <span className="font-normal">No longer shared with you</span>
                            </span>
                          ) : (
                            <Link
                              key={recording.id}
                              href={`/recordings/${recording.id}`}
                              className="inline-flex flex-wrap items-center gap-2 rounded-pill border border-status-info-border bg-status-info-bg px-3 py-1 text-xs font-semibold text-status-info-fg transition-colors hover:border-status-info-border hover:text-status-info-fg"
                            >
                              <FileAudio className="h-3.5 w-3.5" />
                              {recording.name}
                              <RecordingAttentionBadge recordingId={recording.id} />
                            </Link>
                          ),
                        )}
                      </div>
                    </div>

                    <div className="flex flex-wrap gap-2">
                      <ButtonBase
                        data-ui-fill="card"
                        data-ui-border="full" chrome="action"
                        type="button"
                        onClick={() => beginEdit(task)}
                        disabled={isBusy}
                        className="inline-flex items-center gap-2 rounded-2xl border border-surface-border bg-surface-card px-3 py-2.5 text-sm font-semibold text-contrast-muted hover:border-action-border hover:text-action-text disabled:opacity-60"
                      >
                        <Pencil className="h-4 w-4" />
                        Edit
                      </ButtonBase>
                      {!task.archived_at && (
                        <ButtonBase
                          data-ui-fill="card"
                          data-ui-border="full" chrome="action"
                          type="button"
                          {...loadingButtonProps(isBusy, undefined, () =>
                            void handleTaskUpdate(
                              task,
                              { completed: !task.completed_at },
                              task.completed_at
                                ? "Task reopened."
                                : "Task completed.",
                            )
                          )}
                          className="inline-flex items-center gap-2 rounded-2xl border border-surface-border bg-surface-card px-3 py-2.5 text-sm font-semibold text-contrast-muted hover:border-status-success-border hover:text-status-success-fg disabled:opacity-60 aria-disabled:opacity-60"
                        >
                          {task.completed_at ? (
                            <RotateCcw className="h-4 w-4" />
                          ) : (
                            <Check className="h-4 w-4" />
                          )}
                          {task.completed_at ? "Reopen" : "Complete"}
                        </ButtonBase>
                      )}
                      <ButtonBase
                        data-ui-fill="card"
                        data-ui-border="full" chrome="action"
                        type="button"
                        {...loadingButtonProps(isBusy, undefined, () =>
                          void handleTaskUpdate(
                            task,
                            { archived: !task.archived_at },
                            task.archived_at
                              ? "Task restored."
                              : "Task archived.",
                          )
                        )}
                        className="inline-flex items-center gap-2 rounded-2xl border border-surface-border bg-surface-card px-3 py-2.5 text-sm font-semibold text-contrast-muted hover:border-status-warning-border hover:text-status-warning-fg disabled:opacity-60 aria-disabled:opacity-60"
                      >
                        {task.archived_at ? (
                          <ArchiveRestore className="h-4 w-4" />
                        ) : (
                          <Archive className="h-4 w-4" />
                        )}
                        {task.archived_at ? "Restore" : "Archive"}
                      </ButtonBase>
                      <ButtonBase
                        data-ui-fill="card"
                        data-ui-border="full" chrome="action"
                        type="button"
                        {...loadingButtonProps(isBusy, undefined, () => void handleDeleteTask(task))}
                        className="inline-flex items-center gap-2 rounded-2xl border border-surface-border bg-surface-card px-3 py-2.5 text-sm font-semibold text-contrast-muted hover:border-status-danger-border hover:text-status-danger-fg disabled:opacity-60 aria-disabled:opacity-60"
                      >
                        {isBusy ? (
                          <Loader2 className="h-4 w-4 animate-spin" />
                        ) : (
                          <Trash2 className="h-4 w-4" />
                        )}
                        Delete
                      </ButtonBase>
                    </div>
                  </div>
                )}
              </SurfaceBase>
            );
          })
        )}
      </section>
      <TaskDeadlineModal
        isOpen={deadlineTarget !== null}
        taskTitle={deadlineModalTitle}
        value={deadlineModalValue}
        timeZone={timeZone}
        onClose={() => setDeadlineTarget(null)}
        onSave={handleSaveDeadline}
      />
    </Workspace>
  );
}
