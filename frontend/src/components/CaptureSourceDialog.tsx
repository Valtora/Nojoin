"use client";

import { useCallback, useState } from "react";

import { useCapture } from "@/lib/capture/CaptureProvider";
import type {
  CaptureDisplaySurface,
  CaptureMode,
  CaptureSourceChoice,
} from "@/lib/capture/shared";
import { RECORDING_UPDATED_EVENT } from "@/lib/recordingEvents";

import Button from "./ui/Button";
import Modal from "./ui/Modal";
import { useResumeRecoveryOffer } from "./useResumeRecoveryOffer";
import { useStartMeeting } from "./useStartMeeting";

interface SourceChoiceButton {
  mode: CaptureMode;
  label: string;
}

interface SourceChoiceCopy {
  title: string;
  paragraphs: string[];
  /**
   * The sources offered, in the footer's order. The last is the primary
   * action, focused when the dialog opens.
   */
  choices: SourceChoiceButton[];
}

interface SourceChoiceOptions {
  /** The browser can record an audio device (issue #793), so the chooser offers it. */
  audioDevice?: boolean;
}

const STAYS_PAUSED = "The recording stays paused until you choose.";
const NOT_SHARED =
  "You didn't share a tab, window or screen, so Nojoin can't record the meeting's system audio.";

const NO_SOUND: Record<CaptureDisplaySurface | "unknown", string> = {
  browser:
    "Nojoin can see the tab you shared but can't hear it. Share it again and leave Also share tab audio on.",
  window:
    "Your browser can't share the sound of a single window. Share the meeting's tab instead, or your entire screen with Also share system audio on.",
  monitor:
    "Nojoin can see your screen but can't hear it. Share it again and turn on Also share system audio. On a Mac, if the picker has no audio option, share the meeting's tab instead.",
  unknown:
    "Nojoin can see what you shared but can't hear it. Share it again and turn on the picker's audio option.",
};

/** The dialog's words for each question, at Start and at Resume. */
export function sourceChoiceCopy(
  choice: CaptureSourceChoice,
  options: SourceChoiceOptions = {},
): SourceChoiceCopy {
  const resuming = choice.action === "resume";
  const microphoneOnly = resuming ? "Resume microphone only" : "Record microphone only";
  const microphoneChoice = (label: string): SourceChoiceButton => ({ mode: "microphone_only", label });
  const shareChoice = (label: string): SourceChoiceButton => ({ mode: "shared_audio", label });
  switch (choice.reason) {
    case "ask":
      return {
        title: "Choose what to record",
        paragraphs: options.audioDevice
          ? [
              resuming
                ? "Resume with your microphone and the meeting's system audio, with your microphone and the audio device chosen in Settings, or with your microphone only."
                : "Record your microphone with the meeting's system audio, with the audio device chosen in Settings, or on its own for a meeting in the room or a call on speaker.",
              ...(resuming ? [STAYS_PAUSED] : []),
            ]
          : resuming
            ? [
                "Resume with the meeting's system audio and your microphone, or with your microphone only.",
                STAYS_PAUSED,
              ]
            : [
                "Record the meeting's system audio and your microphone, or only your microphone for a meeting in the room or a call on speaker.",
              ],
        choices: [
          microphoneChoice("Microphone only"),
          ...(options.audioDevice
            ? [{ mode: "loopback_device" as const, label: "Microphone and an audio device" }]
            : []),
          shareChoice("Microphone and system audio"),
        ],
      };
    case "cancelled":
      return {
        title: resuming ? "Resume with your microphone only?" : "Record your microphone only?",
        paragraphs: resuming
          ? [NOT_SHARED, STAYS_PAUSED]
          : [
              NOT_SHARED,
              "For a meeting in the room, or a call on speaker, your microphone records everyone it can hear.",
            ],
        choices: [shareChoice("Share system audio"), microphoneChoice(microphoneOnly)],
      };
    case "refused":
      return {
        title: "Your browser didn't share system audio",
        paragraphs: [
          "The browser or your computer refused to share the screen. On a Mac, allow screen recording for your browser in System Settings > Privacy & Security, then try again.",
          resuming ? "Or resume with your microphone only." : "Or record your microphone only.",
        ],
        choices: [shareChoice("Share system audio"), microphoneChoice(microphoneOnly)],
      };
    case "no_audio":
      return {
        title: "Your share has no sound",
        paragraphs: [
          NO_SOUND[choice.displaySurface ?? "unknown"],
          ...(resuming ? [STAYS_PAUSED] : []),
        ],
        choices: [microphoneChoice(microphoneOnly), shareChoice("Share again")],
      };
    case "device_unset":
      return {
        title: "Choose an audio device first",
        paragraphs: [
          "Microphone and an audio device records an input that carries what this computer plays, such as a monitor of your speakers. Choose one beside Microphone in Settings > Recording.",
          resuming ? STAYS_PAUSED : "Or record your microphone only.",
        ],
        choices: [microphoneChoice(microphoneOnly)],
      };
    case "device_unavailable":
      return {
        title: "Your audio device isn't available",
        paragraphs: [
          "The audio device chosen in Settings > Recording isn't connected, or the browser can't find it. Connect it and select Try again, or choose another device there.",
          resuming ? STAYS_PAUSED : "Or record your microphone only.",
        ],
        choices: [
          { mode: "loopback_device", label: "Try again" },
          microphoneChoice(microphoneOnly),
        ],
      };
  }
}

const announceStarted = () => window.dispatchEvent(new Event(RECORDING_UPDATED_EVENT));

/**
 * Asks which source to record from (issue #958): under Ask each time before
 * the share picker opens, after a share that was cancelled, refused or came
 * back without sound, and when the audio device for Microphone and an audio
 * device is not chosen or not there (issue #793). Each choice is its own
 * click, so a share opened from here has the user activation the browser's
 * picker needs.
 */
export default function CaptureSourceDialog() {
  const { dismissSourceChoice, sourceChoice, support } = useCapture();
  const startMeeting = useStartMeeting(announceStarted);
  const resumeOffer = useResumeRecoveryOffer();
  // Kept while the dialog animates closed, so its words do not vanish first.
  const [shown, setShown] = useState<CaptureSourceChoice | null>(sourceChoice);
  if (sourceChoice && sourceChoice !== shown) {
    setShown(sourceChoice);
  }

  const choose = useCallback((mode: CaptureMode) => {
    if (!sourceChoice) return;
    dismissSourceChoice();
    if (sourceChoice.action === "resume" && sourceChoice.recordingId) {
      void resumeOffer(sourceChoice.recordingId, mode);
    } else {
      void startMeeting(mode);
    }
  }, [dismissSourceChoice, resumeOffer, sourceChoice, startMeeting]);

  if (!shown) return null;
  const copy = sourceChoiceCopy(shown, { audioDevice: Boolean(support.loopbackDevice) });
  const secondary = copy.choices.slice(0, -1);
  const primary = copy.choices[copy.choices.length - 1];

  return (
    <Modal
      open={sourceChoice !== null}
      onClose={dismissSourceChoice}
      title={copy.title}
      size="lg"
      hideCloseButton
      footer={
        <>
          <Button variant="ghost" onClick={dismissSourceChoice}>
            Cancel
          </Button>
          {secondary.map((button) => (
            <Button key={button.mode} variant="secondary" onClick={() => choose(button.mode)}>
              {button.label}
            </Button>
          ))}
          <Button variant="primary" data-autofocus onClick={() => choose(primary.mode)}>
            {primary.label}
          </Button>
        </>
      }
    >
      <div className="space-y-2 text-sm leading-6 text-contrast-helper">
        {copy.paragraphs.map((paragraph) => (
          <p key={paragraph}>{paragraph}</p>
        ))}
      </div>
    </Modal>
  );
}
