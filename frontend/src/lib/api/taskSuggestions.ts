import type {
  RecordingId,
  TaskSuggestionAddEntry,
  TaskSuggestionAddResult,
  TaskSuggestions,
} from "@/types";
import api from "./client";

const path = (recordingId: RecordingId, action = "") =>
  `/transcripts/${recordingId}/task-suggestions${action ? `/${action}` : ""}`;

/** A meeting's suggested tasks, without those the caller dismissed or already added. */
export const getTaskSuggestions = async (recordingId: RecordingId): Promise<TaskSuggestions> =>
  (await api.get<TaskSuggestions>(path(recordingId))).data;

/** Ask the caller's AI provider for the meeting's action items. Replaces the meeting's list once done. */
export const generateTaskSuggestions = async (
  recordingId: RecordingId,
): Promise<TaskSuggestions> =>
  (await api.post<TaskSuggestions>(path(recordingId, "generate"))).data;

/** Hide a suggested task from the caller on this meeting, for good. */
export const dismissTaskSuggestion = async (
  recordingId: RecordingId,
  key: string,
): Promise<TaskSuggestions> =>
  (await api.post<TaskSuggestions>(path(recordingId, "dismiss"), { key })).data;

/**
 * Add suggestions to the caller's own tasks, each linked to the meeting. A
 * suggestion already added or dismissed creates nothing and comes back in `already`.
 */
export const addTaskSuggestions = async (
  recordingId: RecordingId,
  entries: TaskSuggestionAddEntry[],
): Promise<TaskSuggestionAddResult> =>
  (await api.post<TaskSuggestionAddResult>(path(recordingId, "add"), { entries })).data;
