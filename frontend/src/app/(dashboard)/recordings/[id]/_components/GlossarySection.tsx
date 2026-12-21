"use client";

import GlossarySuggestionsView from "@/components/glossary/GlossarySuggestionsView";
import { RecordingStatus, type Recording } from "@/types";

interface GlossarySectionProps {
  active: boolean;
  recording: Pick<Recording, "id" | "status">;
}

/**
 * The Glossary tab: terms the AI suggests from this meeting for the caller's
 * own glossary. Mounted only while the tab is open, so it reads nothing and
 * polls nothing in the background, and every state of the recording shows it.
 */
export default function GlossarySection({ active, recording }: GlossarySectionProps) {
  return (
    <div
      role="tabpanel"
      id="panel-glossary"
      aria-labelledby="tab-glossary"
      className={`absolute inset-0 flex flex-col ${active ? "z-10 visible" : "z-0 invisible"}`}
    >
      {active && (
        <GlossarySuggestionsView
          key={recording.id}
          recordingId={recording.id}
          processed={recording.status === RecordingStatus.PROCESSED}
        />
      )}
    </div>
  );
}
