"use client";

import GlossarySuggestionsView, {
  type GlossaryDraft,
} from "@/components/glossary/GlossarySuggestionsView";
import { useSuggestionDrafts } from "@/components/suggestions/useSuggestionDrafts";
import { RecordingStatus, type Recording } from "@/types";

interface GlossarySectionProps {
  active: boolean;
  recording: Pick<Recording, "id" | "status">;
}

/**
 * The Glossary tab: terms the AI suggests from this meeting for the caller's
 * own glossary. The list is mounted only while the tab is open, so it reads
 * nothing and polls nothing in the background, and every state of the
 * recording shows it. Edits not added yet are held here, so they survive a
 * look at another tab, and another meeting starts with none.
 */
export default function GlossarySection(props: GlossarySectionProps) {
  return <GlossaryPanel key={props.recording.id} {...props} />;
}

function GlossaryPanel({ active, recording }: GlossarySectionProps) {
  const drafts = useSuggestionDrafts<GlossaryDraft>();
  return (
    <div
      role="tabpanel"
      id="panel-glossary"
      aria-labelledby="tab-glossary"
      className={`absolute inset-0 flex flex-col ${active ? "z-10 visible" : "z-0 invisible"}`}
    >
      {active && (
        <GlossarySuggestionsView
          recordingId={recording.id}
          processed={recording.status === RecordingStatus.PROCESSED}
          drafts={drafts}
        />
      )}
    </div>
  );
}
