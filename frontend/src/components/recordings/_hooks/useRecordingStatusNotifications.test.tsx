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
    processing_step?: string,
  ) =>
    ({
      id: "rec-1",
      name: "Weekly sync",
      status,
      access,
      transcript: null,
      ...(failed_after_transcription ? { failed_after_transcription } : {}),
      ...(processing_step ? { processing_step } : {}),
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
    const step = "System Error: calendar link failed";
    const { rerender } = watch(listed(RecordingStatus.PROCESSING, "owner"));
    rerender({ recordings: [listed(RecordingStatus.ERROR, "owner", undefined, step)] });

    rerender({ recordings: [listed(RecordingStatus.PROCESSED, "owner", "other", step)] });

    // The run is in error for a moment before its transcript moves it on.
    expect(toasts()).toEqual([
      { type: "error", message: `"Weekly sync": ${step}` },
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

describe("useRecordingStatusNotifications for a failed run on the recordings list", () => {
  beforeEach(() => {
    useNotificationStore.setState({ activeNotifications: [], history: [] });
  });

  // The list carries no transcript: only the status and the step.
  const listed = (status: RecordingStatus, access: Recording["access"], step?: string) =>
    ({
      id: "rec-1",
      name: "Weekly sync",
      status,
      access,
      transcript: null,
      ...(step ? { processing_step: step } : {}),
    }) as unknown as Recording;

  it.each([
    ["owner", `"Weekly sync": ${OOM_MESSAGE}`],
    ["edit", `"Weekly sync": ${OOM_MESSAGE}`],
    ["view", '"Weekly sync" could not be processed.'],
  ] as const)("tells someone with %s access", (access, message) => {
    const { rerender } = watch(listed(RecordingStatus.PROCESSING, access));

    rerender({ recordings: [listed(RecordingStatus.ERROR, access, OOM_MESSAGE)] });

    expect(errorToasts()).toEqual([message]);
  });

  it("says a run failed when it stored no step", () => {
    const { rerender } = watch(listed(RecordingStatus.QUEUED, "owner"));

    rerender({ recordings: [listed(RecordingStatus.ERROR, "owner")] });

    expect(errorToasts()).toEqual(['Processing failed for "Weekly sync"']);
  });

  it("stays quiet about a recording that was in error on load", () => {
    const failed = listed(RecordingStatus.ERROR, "owner", OOM_MESSAGE);
    const { rerender } = watch(failed);

    rerender({ recordings: [{ ...failed }] });

    expect(errorToasts()).toEqual([]);
  });
});

describe("useRecordingStatusNotifications for the statuses on the recordings list", () => {
  beforeEach(() => {
    useNotificationStore.setState({ activeNotifications: [], history: [] });
  });

  // A list row: the two statuses in place of a transcript.
  const row = (status: RecordingStatus, transcript_status: string, notes_status: string) =>
    ({
      id: "rec-1",
      name: "Weekly sync",
      status,
      access: "view",
      transcript: null,
      transcript_status,
      notes_status,
    }) as unknown as Recording;

  const toasts = () =>
    useNotificationStore
      .getState()
      .activeNotifications.map(({ type, message }) => ({ type, message }));

  it("says the transcript is ready", () => {
    const { rerender } = watch(row(RecordingStatus.PROCESSING, "processing", "pending"));

    rerender({ recordings: [row(RecordingStatus.PROCESSING, "completed", "pending")] });

    expect(toasts()).toEqual([{ type: "success", message: 'Transcript ready for "Weekly sync"' }]);
  });

  it("says the notes were written", () => {
    const { rerender } = watch(row(RecordingStatus.PROCESSED, "completed", "generating"));

    rerender({ recordings: [row(RecordingStatus.PROCESSED, "completed", "completed")] });

    expect(toasts()).toEqual([
      { type: "success", message: 'Meeting notes generated for "Weekly sync"' },
    ]);
  });

  it("says the notes failed, leaving why to the meeting's page", () => {
    const { rerender } = watch(row(RecordingStatus.PROCESSED, "completed", "generating"));

    rerender({ recordings: [row(RecordingStatus.PROCESSED, "completed", "error")] });

    expect(toasts()).toEqual([{ type: "error", message: 'Meeting notes failed for "Weekly sync"' }]);
  });
});
