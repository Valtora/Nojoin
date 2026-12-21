import type { GlossaryAddResult, GlossarySuggestions, RecordingId } from "@/types";
import api from "./client";

const path = (recordingId: RecordingId, action = "") =>
  `/transcripts/${recordingId}/glossary-suggestions${action ? `/${action}` : ""}`;

/** A meeting's suggested glossary terms, without those the caller already has or dismissed. */
export const getGlossarySuggestions = async (
  recordingId: RecordingId,
): Promise<GlossarySuggestions> => (await api.get<GlossarySuggestions>(path(recordingId))).data;

/** Ask the caller's AI provider for the meeting's terms. Replaces the meeting's list once done. */
export const generateGlossarySuggestions = async (
  recordingId: RecordingId,
): Promise<GlossarySuggestions> =>
  (await api.post<GlossarySuggestions>(path(recordingId, "generate"))).data;

/** Hide a suggested term from the caller on this meeting, for good. */
export const dismissGlossarySuggestion = async (
  recordingId: RecordingId,
  term: string,
): Promise<GlossarySuggestions> =>
  (await api.post<GlossarySuggestions>(path(recordingId, "dismiss"), { term })).data;

/**
 * Add lines to the caller's own glossary, written on the server in one go.
 * `term` names the suggestion a line came from, so an edit that renames the
 * term still clears that suggestion.
 */
export const addGlossarySuggestions = async (
  recordingId: RecordingId,
  entries: { line: string; term?: string }[],
): Promise<GlossaryAddResult> =>
  (await api.post<GlossaryAddResult>(path(recordingId, "add"), { entries })).data;
