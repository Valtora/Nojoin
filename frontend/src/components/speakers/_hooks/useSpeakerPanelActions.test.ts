import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import * as api from "@/lib/api";
import { useNotificationStore } from "@/lib/notificationStore";
import type { MergedRecordingSpeaker, RecordingSpeaker } from "@/types";

import { type SpeakerPanelActions, useSpeakerPanelActions } from "./useSpeakerPanelActions";
import type { SpeakerPanelEntry } from "./useSpeakerPanelEntries";

vi.mock("@/lib/api", () => ({
  confirmSpeakerName: vi.fn(),
  deleteRecordingSpeaker: vi.fn(),
  dismissSpeakerName: vi.fn(),
  extractVoiceprint: vi.fn(),
  mergeRecordingSpeakers: vi.fn(),
  promoteToGlobalSpeaker: vi.fn(),
  unmergeRecordingSpeaker: vi.fn(),
  updateSpeaker: vi.fn(),
}));

const speaker = {
  id: 1,
  diarization_label: "SPEAKER_00",
  local_name: "Alice Example",
} as RecordingSpeaker;

const entry = {
  displayName: "Alice Example",
  speaker,
  members: [speaker],
  labels: ["SPEAKER_00"],
} as unknown as SpeakerPanelEntry;

const cluster = { diarization_label: "SPEAKER_02" } as MergedRecordingSpeaker;

const REASON = "Reprocess this recording before changing its speakers.";

type Run = (actions: SpeakerPanelActions) => unknown;

/** Each action, the request it sends and what it says when no reason came back. */
const ACTIONS: [string, keyof typeof api, string, Run, Run?][] = [
  ["rename", "updateSpeaker", "Failed to rename speaker.", (a) => a.assignIdentity(entry, "Bob Example")],
  ["merge", "mergeRecordingSpeakers", "Failed to merge speakers.", (a) => a.mergeInto(entry, "SPEAKER_01")],
  ["delete", "deleteRecordingSpeaker", "Failed to delete speaker.", (a) => a.confirmDelete(), (a) => a.requestDelete(entry)],
  ["voiceprint", "extractVoiceprint", "Failed to extract voiceprint.", (a) => a.createVoiceprint(entry)],
  ["promote", "promoteToGlobalSpeaker", "Failed to add the speaker to People.", (a) => a.promoteToGlobal(entry)],
  ["undo merge", "unmergeRecordingSpeaker", "Failed to undo the speaker merge.", (a) => a.undoMerge(cluster)],
];

describe("useSpeakerPanelActions", () => {
  beforeEach(() => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    useNotificationStore.setState({ activeNotifications: [] });
  });

  const fail = async (request: keyof typeof api, error: unknown, run: Run, before?: Run) => {
    vi.mocked(api[request] as () => Promise<unknown>).mockRejectedValueOnce(error);
    const { result } = renderHook(() =>
      useSpeakerPanelActions({
        recordingId: "rec-1",
        onRefresh: vi.fn(),
        closeContextMenu: vi.fn(),
      }),
    );
    act(() => void before?.(result.current));
    await act(async () => void (await run(result.current)));
    return useNotificationStore.getState().activeNotifications.map(({ type, message }) => ({ type, message }));
  };

  it.each(ACTIONS)("shows the server's reason once when a %s is refused", async (_, request, _fallback, run, before) => {
    const refused = { response: { status: 409, data: { detail: REASON } } };

    expect(await fail(request, refused, run, before)).toEqual([{ type: "error", message: REASON }]);
  });

  it.each(ACTIONS)("names the action when a %s fails without a reason", async (_, request, fallback, run, before) => {
    expect(await fail(request, new Error("Network Error"), run, before)).toEqual([
      { type: "error", message: fallback },
    ]);
  });
});
