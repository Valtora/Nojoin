"use client";

import { useId } from "react";
import Link from "next/link";
import { Loader2 } from "lucide-react";

import Button from "@/components/ui/Button";
import { InputBase } from "@/components/ui/nativeBases";
import { TOUCH_TARGET_SQUARE } from "@/components/ui/touchTarget";
import type { UserTask } from "@/types";

/**
 * The caller's own tasks linked to a meeting, at the top of its Tasks tab:
 * complete or reopen each, and open it in the Tasks workspace. The tab holds
 * the scrolling, so this is the list alone.
 */
export default function RecordingTasks({
  tasks,
  busyTaskId,
  onToggle,
  failed = false,
  retrying = false,
  onRetry,
}: {
  tasks: UserTask[];
  busyTaskId: number | null;
  onToggle: (task: UserTask) => Promise<void>;
  /** The linked tasks could not be loaded. */
  failed?: boolean;
  retrying?: boolean;
  onRetry?: () => void;
}) {
  const idPrefix = useId();
  if (failed) {
    return (
      <div>
        <p className="text-sm text-contrast-helper">
          The tasks linked to this meeting could not be loaded.
        </p>
        <Button size="sm" className="mt-3" loading={retrying} onClick={onRetry}>
          Try again
        </Button>
      </div>
    );
  }
  if (tasks.length === 0) {
    return (
      <p className="text-sm text-contrast-helper">
        None of your tasks are linked to this meeting yet.
      </p>
    );
  }
  return (
    <ul aria-label="Linked tasks" className="-mx-1 space-y-2">
      {tasks.map((task) => {
        // An archived task is read-only here, as the Tasks page offers it no
        // Complete or Reopen; its box still shows whether it was done.
        const archivedId = task.archived_at ? `${idPrefix}-archived-${task.id}` : undefined;
        const savingId = busyTaskId === task.id ? `${idPrefix}-saving-${task.id}` : undefined;
        // Another task is saving. The box stays focusable, as the saving one
        // does, so a click on it moves focus there rather than to the page.
        // The click changes nothing: the box is controlled, so React puts it
        // back, and the hook ignores a second toggle anyway. Cancelling the
        // click instead left it ticked.
        const waiting = busyTaskId !== null && !savingId && !archivedId;
        return (
          <li key={task.id} className="flex items-start gap-2 rounded-lg p-1">
            {/* The label is the box's target: 24px, or 44px on a touch screen,
                in px so the smaller root of compact and dense keeps them. */}
            <label className={`flex h-[24px] w-[24px] shrink-0 items-center justify-center ${TOUCH_TARGET_SQUARE} ${archivedId || waiting ? "cursor-not-allowed" : "cursor-pointer"}`}>
              <InputBase
                type="checkbox"
                checked={Boolean(task.completed_at)}
                disabled={Boolean(archivedId)}
                aria-disabled={waiting || undefined}
                aria-busy={Boolean(savingId)}
                aria-describedby={archivedId ?? savingId}
                aria-label={`Mark ${task.title} ${task.completed_at ? "incomplete" : "complete"}`}
                onChange={() => { if (!archivedId && !waiting) void onToggle(task); }}
                className="h-4 w-4 shrink-0 accent-action aria-disabled:opacity-60 pointer-coarse:h-5 pointer-coarse:w-5"
              />
            </label>
            <div className="min-w-0 py-0.5 text-sm pointer-coarse:py-3">
              <Link href={`/tasks?task=${task.id}`} title="Open in Tasks"
                className={`break-words underline-offset-2 hover:underline ${task.completed_at ? "text-contrast-helper line-through" : "text-foreground"}`}>
                {task.title}
              </Link>
              {archivedId && <p id={archivedId} className="text-xs text-contrast-helper">Archived</p>}
              {savingId && (
                <p id={savingId} className="flex items-center gap-1 text-xs text-contrast-helper">
                  <Loader2 aria-hidden="true" className="h-3 w-3 motion-safe:animate-spin" />
                  Saving...
                </p>
              )}
            </div>
          </li>
        );
      })}
    </ul>
  );
}
