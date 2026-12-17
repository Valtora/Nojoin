"use client";

import { useEffect, useRef } from "react";

import { Recording, RecordingId, RecordingStatus } from "@/types";
import { useNotificationStore } from "@/lib/notificationStore";
import { canEditRecording } from "@/lib/sharing/access";
import { notesErrorDetail } from "@/lib/transcriptErrors";

/** What went wrong in a run that failed after transcription, by the stage it names (#1281). */
const FAILED_AFTER_TRANSCRIPTION: Record<string, string> = {
  speakers: "its speakers could not be identified",
  other: "a step after transcription failed",
};

/**
 * Why a run failed, as the caller may read it. The stored reason can carry an
 * exception's text or the transcription service's reply, so someone who can
 * only view the meeting reads that it failed and nothing stored.
 */
const failedRunMessage = (rec: Recording): string => {
  if (!canEditRecording(rec)) return `"${rec.name}" could not be processed.`;
  // A failed transcription's message already reads "Transcription failed: ...".
  const reason = rec.transcript?.transcript_status === "error"
    ? rec.transcript.error_message
    : rec.processing_step;
  return reason ? `"${rec.name}": ${reason}` : `Processing failed for "${rec.name}"`;
};

/**
 * Watches a recordings list for status transitions and raises the matching
 * toast notifications (processing complete, processed with a problem or
 * failed), for {@link Sidebar}.
 *
 * The list carries no transcript: a failed run is reported from the
 * recording's status, and the notes and "Transcript ready" notifications read
 * the two statuses the list's rows carry in its place.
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
      // A failed transcription and every other failed run end in ERROR (#1281).
      if (
        prevStatus &&
        prevStatus !== RecordingStatus.ERROR &&
        rec.status === RecordingStatus.ERROR
      ) {
        addNotification({ type: "error", message: failedRunMessage(rec) });
      }
      prevRecordingsRef.current.set(rec.id, rec.status);

      // Check Notes Status (Specific)
      const currentNotesStatus = rec.transcript?.notes_status ?? rec.notes_status;
      const currentTranscriptStatus =
        rec.transcript?.transcript_status ?? rec.transcript_status;
      if (rec.transcript || rec.transcript_status !== undefined) {
        const prevNotesStatus = prevNotesStatusRef.current.get(rec.id);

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
          // Why is the detail read's to say; a list row carries no transcript.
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
