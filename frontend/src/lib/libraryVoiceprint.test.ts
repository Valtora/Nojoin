// @vitest-environment node

import { describe, expect, it } from "vitest";

import {
  describeLibraryVoiceprint,
  describeSplitVoiceprints,
  libraryVoiceprintNotices,
} from "./libraryVoiceprint";
import type { LibraryVoiceprintOutcome, SpeakerSplitResult } from "@/types";

const outcome = (
  status: LibraryVoiceprintOutcome["status"],
  speech_seconds: number | null = 12,
): LibraryVoiceprintOutcome => ({
  status,
  speech_seconds,
  required_speech_seconds: 20,
});

describe("describeLibraryVoiceprint", () => {
  it("points a locked voiceprint to Unlock, which keeps it, not to deleting it", () => {
    expect(describeLibraryVoiceprint(outcome("skipped_locked"), "Dana")).toBe(
      "Voiceprint not updated: Dana's voiceprint is locked. To let this speaker update it, choose Unlock voiceprint in Dana's details under People, then link the speaker again. Lock it again afterwards to keep it.",
    );
    expect(describeLibraryVoiceprint(outcome("skipped_locked"))).toBe(
      "Voiceprint not updated: the person's voiceprint is locked. To let this speaker update it, choose Unlock voiceprint in the person's details under People, then link the speaker again. Lock it again afterwards to keep it.",
    );
  });

  it("says an outdated recording voiceprint counts once it is re-extracted", () => {
    expect(describeLibraryVoiceprint(outcome("skipped_outdated", null))).toBe(
      "Voiceprint not updated yet: this recording's voiceprint was made by an older version of Nojoin. It is re-extracted automatically and counts towards the person's voiceprint after that.",
    );
  });
});

describe("libraryVoiceprintNotices", () => {
  it("gives one notice per distinct message", () => {
    const short = { library_voiceprint: outcome("skipped_insufficient_speech") };
    expect(
      libraryVoiceprintNotices([
        short,
        short,
        { library_voiceprint: outcome("saved", 30) },
        { library_voiceprint: null },
      ]),
    ).toEqual([
      "Voiceprint not saved: 12 s of clear speech, 20 s needed. A later recording linked to this person with at least 20 s of clear speech will save it.",
    ]);
  });
});

describe("describeSplitVoiceprints", () => {
  const split = (
    target: LibraryVoiceprintOutcome,
    original: LibraryVoiceprintOutcome,
    hasVoiceprint: boolean,
  ): SpeakerSplitResult => ({
    id: 8,
    name: "Robin",
    has_voiceprint: hasVoiceprint,
    is_voiceprint_locked: hasVoiceprint,
    library_voiceprint: target,
    original_library_voiceprint: original,
  });

  it("says when the original's voiceprint came from their other recordings", () => {
    expect(
      describeSplitVoiceprints(
        split(outcome("saved", 25), outcome("saved_from_other_recordings", 30), true),
        "Dana",
      )[1],
    ).toBe(
      "Dana's voiceprint was rebuilt from Dana's other recordings: no recording's remaining clips hold 20 s of clear speech.",
    );
  });

  it("says when the moved clips were too short or too unlike the person", () => {
    expect(
      describeSplitVoiceprints(
        split(outcome("skipped_insufficient_speech", 12), outcome("saved", 25), false),
        "Dana",
      ),
    ).toEqual([
      "Robin has no voiceprint yet: no recording's moved clips hold 20 s of clear speech (the most was 12 s). A later recording linked to Robin with at least 20 s of clear speech will save it.",
      "Dana's voiceprint was rebuilt from the clips that remain.",
    ]);
    expect(
      describeSplitVoiceprints(
        split(outcome("skipped_drift", 25), outcome("saved", 25), true),
        "Dana",
      )[0],
    ).toBe(
      "Robin's voiceprint was left as it was: the moved clips sound too unlike it. Check that the name is right.",
    );
    expect(
      describeSplitVoiceprints(
        split(outcome("skipped_insufficient_speech", null), outcome("saved", 25), true),
        "Dana",
      )[0],
    ).toBe(
      // Robin's voiceprint already exists, so later recordings fold into it:
      // there is nothing left to save.
      "Robin's voiceprint was left as it was: no recording's moved clips hold 20 s of clear speech.",
    );
  });
});
