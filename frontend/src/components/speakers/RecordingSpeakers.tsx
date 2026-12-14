"use client";

import { useCallback, useMemo, type ComponentProps } from "react";
import { RecordingStatus, type Recording, type RecordingSpeaker } from "@/types";
import { isLiveCaptureInProgress } from "@/lib/liveCapture";
import { ownsRecording } from "@/lib/sharing/access";
import SpeakerPanel from "@/components/SpeakerPanel";
import { useLiveSpeakerNaming } from "@/components/transcript/_hooks/useLiveSpeakerNaming";
import type { LiveTranscript } from "@/components/transcript/_hooks/useLiveTranscript";

type Props = Omit<ComponentProps<typeof SpeakerPanel>, "speakers"> & {
  speakers: readonly RecordingSpeaker[];
  recording: Recording;
  liveTranscript?: LiveTranscript;
  readOnly?: boolean;
  onPeopleChanged?: () => Promise<void> | void;
};

/** One speaker presentation for desktop and mobile, including identities without final rows. */
export default function RecordingSpeakers({ recording, liveTranscript, readOnly = false,
  onPeopleChanged, speakers, ...props }: Props) {
  // The live feed's own callbacks are stable; the feed object is new on every
  // read, and a callback built on it would redraw every live speaker's card.
  const applyLiveNames = liveTranscript?.applyLiveSpeakerNames;
  const refreshLive = liveTranscript?.refresh;
  const applyNames = useCallback((names: Record<string, string>) => {
    applyLiveNames?.(names);
  }, [applyLiveNames]);
  const onAccepted = useCallback(async () => {
    refreshLive?.();
    await onPeopleChanged?.();
  }, [refreshLive, onPeopleChanged]);
  const naming = useLiveSpeakerNaming(recording.id, applyNames, onAccepted,
    liveTranscript?.applyLiveSpeakerMerges, liveTranscript?.applyLiveSpeakerSuggestions);
  // Voiceprints and live naming act on the owner's People library and
  // capture, so they stay with the owner of a shared meeting.
  const owner = ownsRecording(recording);
  const capturing = isLiveCaptureInProgress(recording) && !readOnly && owner;
  const panelSpeakers = useMemo(() => [...speakers], [speakers]);
  return <SpeakerPanel {...props} speakers={panelSpeakers} disableEditing={readOnly || props.disableEditing}
    ownsLibrary={owner}
    canSetBackground={!readOnly && !props.disableEditing && recording.status === RecordingStatus.PROCESSED}
    liveSpeakerNames={liveTranscript?.liveSpeakerNames}
    onRenameLiveSpeaker={capturing ? naming.renameLiveSpeaker : undefined}
    onMergeLiveSpeaker={capturing ? naming.mergeLiveSpeaker : undefined}
    liveSpeakerSuggestions={capturing ? liveTranscript?.liveSpeakerSuggestions : undefined}
    liveSpeakerSuggestionSources={liveTranscript?.liveSpeakerSuggestionSources}
    onDismissLiveSpeakerSuggestion={capturing ? naming.dismissLiveSpeakerSuggestion : undefined} />;
}
