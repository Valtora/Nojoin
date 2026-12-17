"use client";

import { useEffect, useRef } from "react";

import { Recording, RecordingId, RecordingStatus } from "@/types";
import { useNotificationStore } from "@/lib/notificationStore";
import { notesErrorDetail } from "@/lib/transcriptErrors";

/** What went wrong in a run that failed after transcription, by the stage it names (#1281). */
const FAILED_AFTER_TRANSCRIPTION: Record<string, string> = {
  speakers: "its speakers could not be identified",
  other: "a step after transcription failed",
};

/**
 * Watches a recordings list for status transitions and raises the matching
 * toast notifications (processing complete or processed with a problem, notes
 * generated/failed, transcript ready), for {@link Sidebar}.
 */
export function useRecordingStatusNotifications(
  recordings: Recording[],
): void {
  const { addNotification } = useNotificationStore();
  const prevRecordingsRef = useRef<Map<RecordingId, RecordingStatus>>(new Map());
  const prevNotesStatusRef = useRef<Map<RecordingId, string>>(new Map());
  const prevTranscriptStatusRef = useRef<Map<RecordingId, string>>(new Map());

  useEffect(() => {
    recordings.forEach((rec) => {
      // Check Recording Status (General Processing)
      const prevStatus = prevRecordingsRef.current.get(rec.id);
      if (
        prevStatus &&
        prevStatus !== RecordingStatus.PROCESSED &&
        rec.status === RecordingStatus.PROCESSED
      ) {
        // A run that failed after publishing its transcript also ends here,
        // with what it published, and is not a success.
        const failedStage = rec.failed_after_transcription;
        addNotification(
          failedStage
            ? {
                type: "warning",
                message: `"${rec.name}" was processed with a problem: ${
                  FAILED_AFTER_TRANSCRIPTION[failedStage] ?? FAILED_AFTER_TRANSCRIPTION.other
                }.`,
              }
            : {
                type: "success",
                message: `Processing completed for "${rec.name}"`,
              },
        );
      }
      prevRecordingsRef.current.set(rec.id, rec.status);

      // Check Notes Status (Specific)
      if (rec.transcript) {
        const prevNotesStatus = prevNotesStatusRef.current.get(rec.id);
        const currentNotesStatus = rec.transcript.notes_status;

        if (
          prevNotesStatus &&
          prevNotesStatus !== "completed" &&
          currentNotesStatus === "completed"
        ) {
          addNotification({
            type: "success",
            message: `Meeting notes generated for "${rec.name}"`,
          });
        }
        if (
          prevNotesStatus &&
          prevNotesStatus !== "error" &&
          currentNotesStatus === "error"
        ) {
          const detail = notesErrorDetail(rec.transcript);
          addNotification({
            type: "error",
            message: detail
              ? `Meeting notes failed for "${rec.name}": ${detail}`
              : `Meeting notes failed for "${rec.name}"`,
          });
        }
        prevNotesStatusRef.current.set(rec.id, currentNotesStatus || "pending");

        // Check Transcript Status (Specific)
        const prevTranscriptStatus = prevTranscriptStatusRef.current.get(rec.id);
        const currentTranscriptStatus = rec.transcript.transcript_status;

        if (
          prevTranscriptStatus &&
          prevTranscriptStatus !== "completed" &&
          currentTranscriptStatus === "completed"
        ) {
          addNotification({
            type: "success",
            message: `Transcript ready for "${rec.name}"`,
          });
        }
        // A run first seen without a transcript has no previous transcript
        // status, only an in-flight recording.
        const sawTranscriptionRun =
          prevTranscriptStatus !== undefined ||
          (prevStatus !== undefined && prevStatus !== RecordingStatus.ERROR);
        if (
          sawTranscriptionRun &&
          prevTranscriptStatus !== "error" &&
          currentTranscriptStatus === "error"
        ) {
          // The message already reads "Transcription failed: ...".
          addNotification({
            type: "error",
            message: rec.transcript.error_message
              ? `"${rec.name}": ${rec.transcript.error_message}`
              : `Transcription failed for "${rec.name}"`,
          });
        }
        prevTranscriptStatusRef.current.set(
          rec.id,
          currentTranscriptStatus || "pending",
        );
      } else {
        prevTranscriptStatusRef.current.delete(rec.id);
      }
    });
  }, [recordings, addNotification]);
}
