"use client";

import { useState } from "react";

import { setSpeakersBackground } from "@/lib/api";
import { getErrorMessage } from "@/lib/errors";
import { useNotificationStore } from "@/lib/notificationStore";
import type { RecordingId } from "@/types";

import type { SpeakerPanelEntry } from "./useSpeakerPanelEntries";

export interface BackgroundSpeakers {
  /** The row whose menu opened the move dialog, or null while it is closed. */
  choosing: SpeakerPanelEntry | null;
  setChoosing: (entry: SpeakerPanelEntry | null) => void;
  saving: boolean;
  /** Moves every label of the rows; resolves true once they have moved. */
  moveToBackground: (entries: SpeakerPanelEntry[]) => Promise<boolean>;
  restore: (entry: SpeakerPanelEntry) => Promise<boolean>;
}

const names = (entries: readonly SpeakerPanelEntry[]) =>
  entries.length === 1 ? entries[0].displayName : `${entries.length} speakers`;

/**
 * Moving speakers to the background and back (#1204). Notes are not
 * regenerated: the recording reads as having out-of-date notes, and the notes
 * offer Regenerate, so several moves cost one run.
 */
export function useBackgroundSpeakers(recordingId: RecordingId, onRefresh: () => void): BackgroundSpeakers {
  const { addNotification } = useNotificationStore();
  const [choosing, setChoosing] = useState<SpeakerPanelEntry | null>(null);
  const [saving, setSaving] = useState(false);

  const move = async (entries: SpeakerPanelEntry[], background: boolean) => {
    if (saving || entries.length === 0) return false;
    setSaving(true);
    try {
      await setSpeakersBackground(recordingId, entries.flatMap((entry) => entry.labels), background);
      onRefresh();
      window.dispatchEvent(new CustomEvent("recording-updated", { detail: { recordingId } }));
      addNotification({
        type: "success",
        message: background
          ? `Moved ${names(entries)} to the background.`
          : `Restored ${names(entries)} to the transcript.`,
      });
      return true;
    } catch (error) {
      addNotification({
        type: "error",
        message: getErrorMessage(error, background
          ? "Could not move the speakers to the background."
          : "Could not restore the speaker."),
      });
      return false;
    } finally {
      setSaving(false);
    }
  };

  return {
    choosing,
    setChoosing,
    saving,
    moveToBackground: (entries) => move(entries, true),
    restore: (entry) => move([entry], false),
  };
}
