import { beforeEach, describe, expect, it } from "vitest";
import { renderHook } from "@testing-library/react";

import { useNotificationStore } from "@/lib/notificationStore";
import { RecordingStatus, type Recording } from "@/types";

import { useRecordingStatusNotifications } from "./useRecordingStatusNotifications";

const OOM_MESSAGE =
  "Transcription failed: the GPU ran out of memory (CUDA out of memory) while running parakeet.";

const recording = (
  status: RecordingStatus,
  transcript?: Partial<Recording["transcript"]>,
) =>
  ({
    id: "rec-1",
    name: "Weekly sync",
    status,
    transcript: transcript ? { segments: [], ...transcript } : undefined,
  }) as unknown as Recording;

const errorToasts = () =>
  useNotificationStore
    .getState()
    .activeNotifications.filter((n) => n.type === "error")
    .map((n) => n.message);

const watch = (initial: Recording) =>
  renderHook(({ recordings }) => useRecordingStatusNotifications(recordings), {
    initialProps: { recordings: [initial] },
  });

describe("useRecordingStatusNotifications transcription failures", () => {
  beforeEach(() => {
    useNotificationStore.setState({ activeNotifications: [], history: [] });
  });

  it("raises an error toast when a running transcription fails", () => {
    const { rerender } = watch(
      recording(RecordingStatus.PROCESSING, { transcript_status: "processing" }),
    );

    rerender({
      recordings: [
        recording(RecordingStatus.ERROR, {
          transcript_status: "error",
          error_message: OOM_MESSAGE,
        }),
      ],
    });

    expect(errorToasts()).toEqual([`"Weekly sync": ${OOM_MESSAGE}`]);
  });

  it("raises it for a run first seen without a transcript", () => {
    const { rerender } = watch(recording(RecordingStatus.QUEUED));

    rerender({
      recordings: [
        recording(RecordingStatus.ERROR, {
          transcript_status: "error",
          error_message: OOM_MESSAGE,
        }),
      ],
    });

    expect(errorToasts()).toEqual([`"Weekly sync": ${OOM_MESSAGE}`]);
  });

  it("reports a failed reprocess of a kept transcript, never as ready", () => {
    const { rerender } = watch(
      recording(RecordingStatus.PROCESSED, { transcript_status: "completed" }),
    );
    rerender({
      recordings: [recording(RecordingStatus.PROCESSING, { transcript_status: "pending" })],
    });
    rerender({
      recordings: [
        recording(RecordingStatus.ERROR, {
          transcript_status: "error",
          error_message: OOM_MESSAGE,
        }),
      ],
    });

    expect(errorToasts()).toEqual([`"Weekly sync": ${OOM_MESSAGE}`]);
    expect(useNotificationStore.getState().activeNotifications.map((n) => n.message))
      .not.toContain('Transcript ready for "Weekly sync"');
  });

  it("stays quiet about a failure that was already there on load", () => {
    const failed = recording(RecordingStatus.ERROR, {
      transcript_status: "error",
      error_message: OOM_MESSAGE,
    });
    const { rerender } = watch(failed);

    rerender({ recordings: [{ ...failed }] });

    expect(errorToasts()).toEqual([]);
  });

  it("does not present a transcription failure as the notes error", () => {
    const failed = {
      transcript_status: "error",
      error_message: OOM_MESSAGE,
    } as const;
    const { rerender } = watch(
      recording(RecordingStatus.ERROR, { ...failed, notes_status: "generating" }),
    );

    rerender({
      recordings: [
        recording(RecordingStatus.ERROR, { ...failed, notes_status: "error" }),
      ],
    });

    expect(errorToasts()).toEqual(['Meeting notes failed for "Weekly sync"']);
  });
});

describe("useRecordingStatusNotifications for a run that failed past transcription (#1281)", () => {
  beforeEach(() => {
    useNotificationStore.setState({ activeNotifications: [], history: [] });
  });

  // As the recordings list reads it: no transcript, whatever the caller's level.
  const listed = (
    status: RecordingStatus,
    access: Recording["access"],
    failed_after_transcription?: Recording["failed_after_transcription"],
  ) =>
    ({
      id: "rec-1",
      name: "Weekly sync",
      status,
      access,
      transcript: null,
      ...(failed_after_transcription ? { failed_after_transcription } : {}),
    }) as unknown as Recording;

  const toasts = () =>
    useNotificationStore
      .getState()
      .activeNotifications.map(({ type, message }) => ({ type, message }));

  it.each(["owner", "edit", "view"] as const)(
    "says the meeting was processed with a problem, not that it completed, to someone with %s access",
    (access) => {
      const { rerender } = watch(listed(RecordingStatus.PROCESSING, access));

      rerender({ recordings: [listed(RecordingStatus.PROCESSED, access, "speakers")] });

      expect(toasts()).toEqual([
        {
          type: "warning",
          message: '"Weekly sync" was processed with a problem: its speakers could not be identified.',
        },
      ]);
    },
  );

  it("says so when the list saw the run in error first", () => {
    const { rerender } = watch(listed(RecordingStatus.PROCESSING, "owner"));
    rerender({ recordings: [listed(RecordingStatus.ERROR, "owner")] });

    rerender({ recordings: [listed(RecordingStatus.PROCESSED, "owner", "other")] });

    expect(toasts()).toEqual([
      {
        type: "warning",
        message: '"Weekly sync" was processed with a problem: a step after transcription failed.',
      },
    ]);
  });

  it("still reports a run that finished as completed", () => {
    const { rerender } = watch(listed(RecordingStatus.PROCESSING, "owner"));

    rerender({ recordings: [listed(RecordingStatus.PROCESSED, "owner")] });

    expect(toasts()).toEqual([
      { type: "success", message: 'Processing completed for "Weekly sync"' },
    ]);
  });
});
