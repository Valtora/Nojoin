import { describe, expect, it } from "vitest";

import { archiveWarningNotifications } from "./backupMessages";

const messages = (warnings?: Record<string, number>) =>
  archiveWarningNotifications(warnings).map(({ type, message, persistent }) => ({
    type,
    message,
    persistent,
  }));

describe("archiveWarningNotifications", () => {
  it("says nothing when every file was archived", () => {
    expect(messages(undefined)).toEqual([]);
    expect(
      messages({
        recordings_without_audio: 0,
        recordings_audio_failed: 0,
        documents_without_files: 0,
        documents_failed: 0,
      }),
    ).toEqual([]);
  });

  it("warns about one recording and one document in the singular", () => {
    expect(
      messages({
        recordings_without_audio: 1,
        recordings_audio_failed: 1,
        documents_without_files: 1,
        documents_failed: 1,
      }),
    ).toEqual([
      {
        type: "error",
        message: "1 recording had no audio file on disk and was backed up as metadata only.",
        persistent: true,
      },
      {
        type: "error",
        message:
          "The audio of 1 recording could not be archived, so it was backed up as metadata only. Check the worker logs.",
        persistent: true,
      },
      {
        type: "error",
        message: "1 attached document had no file on disk and was backed up as metadata only.",
        persistent: true,
      },
      {
        type: "error",
        message:
          "The file of 1 attached document could not be archived, so it was backed up as metadata only. Check the worker logs.",
        persistent: true,
      },
    ]);
  });

  it("counts documents in the plural without the recording warnings", () => {
    expect(messages({ documents_without_files: 2, documents_failed: 3 })).toEqual([
      {
        type: "error",
        message: "2 attached documents had no file on disk and were backed up as metadata only.",
        persistent: true,
      },
      {
        type: "error",
        message:
          "The file of 3 attached documents could not be archived, so they were backed up as metadata only. Check the worker logs.",
        persistent: true,
      },
    ]);
  });
});
