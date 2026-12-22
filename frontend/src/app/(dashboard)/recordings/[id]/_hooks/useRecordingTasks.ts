import { useCallback, useEffect, useState } from "react";

import { getUserTasks, updateUserTask } from "@/lib/api";
import { getErrorMessage } from "@/lib/errors";
import { useNotificationStore } from "@/lib/notificationStore";
import type { RecordingId, UserTask } from "@/types";

interface LoadedTasks {
  recordingId: RecordingId;
  tasks: UserTask[];
  failed: boolean;
  /** The attempt that produced this result. */
  attempt: number;
}

/**
 * Linked tasks share the Tasks workspace's persistence and completion path.
 * A failed load leaves `failed` set, so the meeting's Tasks tab shows the
 * failure and **Try again** in place of the list, rather than a toast (#973).
 * `reload` reads them again with the list kept on screen, as after Add makes
 * a task from a suggestion.
 */
export function useRecordingTasks(recordingId: RecordingId | undefined) {
  const [loaded, setLoaded] = useState<LoadedTasks | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [busyTaskId, setBusyTaskId] = useState<number | null>(null);
  const addNotification = useNotificationStore((state) => state.addNotification);

  useEffect(() => {
    if (!recordingId) return;
    let cancelled = false;
    void getUserTasks("all", { recordingId }).then((tasks) => {
      if (!cancelled) setLoaded({ recordingId, tasks, failed: false, attempt });
    }).catch(() => {
      if (!cancelled) setLoaded({ recordingId, tasks: [], failed: true, attempt });
    });
    return () => { cancelled = true; };
  }, [recordingId, attempt]);

  const toggleTask = async (task: UserTask) => {
    if (busyTaskId !== null) return;
    setBusyTaskId(task.id);
    try {
      const updated = await updateUserTask(task.id, { completed: !task.completed_at });
      setLoaded((current) => {
        if (!current || current.recordingId !== recordingId) return current;
        return { ...current, tasks: current.tasks.map((item) => item.id === updated.id ? updated : item) };
      });
    } catch (error: unknown) {
      addNotification({ type: "error", message: getErrorMessage(error, "Failed to update task state.") });
    } finally {
      setBusyTaskId(null);
    }
  };

  const reload = useCallback(() => setAttempt((value) => value + 1), []);
  const current = loaded?.recordingId === recordingId ? loaded : null;
  const loading = Boolean(recordingId) && current === null;
  const failed = current?.failed ?? false;
  return {
    tasks: current?.tasks ?? [],
    loading,
    failed,
    // A failed load stays on screen while its retry runs.
    retrying: failed && current?.attempt !== attempt,
    retry: reload,
    reload,
    busyTaskId,
    toggleTask,
  };
}
