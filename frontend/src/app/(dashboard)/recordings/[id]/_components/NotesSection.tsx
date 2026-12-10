"use client";

import type { NotesSaveOutcome } from "@/lib/notesSave";
import { ButtonBase } from "@/components/ui/nativeBases";
import { memo, useMemo, useState } from "react";
import { FileText, RefreshCw, X } from "lucide-react";

import NotesOutputsView from "@/components/NotesOutputsView";
import RichTextEditor from "@/components/RichTextEditor";
import NotesGenerationControl from "@/components/NotesGenerationControl";
import { canEditRecording } from "@/lib/sharing/access";
import type { Recording } from "@/types";
import { useStableCallback } from "@/components/transcript/_hooks/useStableCallback";

const ReadOnlyNotes = memo(RichTextEditor);
const ignoreChange = () => undefined;

interface NotesSectionProps {
  active: boolean;
  recording: Recording;
  canExport?: boolean;
  inFlight?: boolean;
  hasRetainedPublication?: boolean;
  hasTranscriptText?: boolean;
  isGenerating: boolean;
  canUndo: boolean;
  canRedo: boolean;
  onNotesChange: (
    notes: string,
    baseRevision: () => string | undefined,
  ) => Promise<NotesSaveOutcome> | void;
  onGenerateNotes: (notesTemplateId?: number | null) => Promise<void>;
  onCancelNotes?: (notesRunId: string) => Promise<void>;
  onFindAndReplace: (
    find: string,
    replace: string,
    options?: { caseSensitive?: boolean; useRegex?: boolean },
  ) => void | Promise<void>;
  onUndo: () => void;
  onRedo: () => void;
  onExport: () => void;
}

export default function NotesSection({
  active,
  recording,
  canExport = true,
  inFlight = false,
  hasRetainedPublication = false,
  hasTranscriptText = Boolean(recording.transcript?.text?.trim() ||
    recording.transcript?.segments?.some((segment) => segment.text.trim())),
  isGenerating,
  canUndo,
  canRedo,
  onNotesChange,
  onGenerateNotes,
  onCancelNotes,
  onFindAndReplace,
  onUndo,
  onRedo,
  onExport,
}: NotesSectionProps) {
  // Dismissal is local and deliberately not persisted: the banner is advice,
  // not a task, and it reappears on reload while the notes remain stale.
  const [dismissed, setDismissed] = useState(false);
  const [primarySelected, setPrimarySelected] = useState(true);
  // Editors generate notes too, on their own AI settings.
  const canGenerate = canEditRecording(recording);
  // Only scalar notes state and stable event handlers cross the sets boundary.
  // Live transcript updates and playback ticks must not redraw its editor.
  const changeNotes = useStableCallback(onNotesChange);
  const generateNotes = useStableCallback(onGenerateNotes);
  const cancelNotes = useStableCallback(async (runId: string) => { await onCancelNotes?.(runId); });
  const findAndReplace = useStableCallback(onFindAndReplace);
  const undo = useStableCallback(onUndo);
  const redo = useStableCallback(onRedo);
  const exportNotes = useStableCallback(onExport);
  const notes = recording.transcript?.notes || null;
  const transcriptCompleted = recording.transcript?.transcript_status === "completed";
  const notesGenerating = recording.transcript?.notes_status === "generating";
  const notesRunId = recording.transcript?.notes_run_id;
  const notesProgress = recording.transcript?.notes_progress ?? null;
  const hasCancel = Boolean(onCancelNotes);
  const primaryContent = useMemo(() => inFlight ? <>
    {canGenerate && (transcriptCompleted || (notesGenerating && notesRunId)) &&
      <div className="flex justify-end border-b border-control-border px-3 py-3 md:px-6">
        <NotesGenerationControl label={notes?.trim() ? "Regenerate Notes" : "Generate Notes"}
          isGenerating={isGenerating} step={notesProgress}
          notesRunId={notesRunId} onGenerate={generateNotes} onCancel={hasCancel ? cancelNotes : undefined} />
      </div>}
    {hasRetainedPublication && notes ?
      <ReadOnlyNotes content={notes} editable={false} onChange={ignoreChange} /> :
      <p className="m-auto p-6 text-center text-sm text-contrast-helper">Meeting notes will be available once processing finishes. Add your own notes beneath the transcript.</p>}
  </> : undefined, [inFlight, canGenerate, transcriptCompleted, notesGenerating, notesRunId, notes,
    isGenerating, notesProgress, generateNotes, hasCancel, cancelNotes, hasRetainedPublication]);
  const setsReadOnly = !canGenerate || inFlight && hasRetainedPublication;
  const showStaleBanner =
    primarySelected &&
    canGenerate &&
    !inFlight &&
    !isGenerating &&
    !dismissed &&
    !!recording.transcript?.notes_stale_documents &&
    !!recording.transcript?.notes;

  return (
    <div
      role="tabpanel"
      id="panel-notes"
      aria-labelledby="tab-notes"
      className={`absolute inset-0 flex flex-col ${active ? "z-10 visible" : "z-0 invisible"}`}
    >
      {showStaleBanner && (
        <div className="flex items-start gap-3 border-b border-status-warning-border bg-status-warning-bg px-4 py-3">
          <FileText className="mt-0.5 h-4 w-4 flex-shrink-0 text-status-warning-fg" />
          <p className="min-w-0 flex-1 text-sm text-status-warning-fg">
            A document was added, or a note&apos;s file turned on or off for the
            notes, after these notes were written, so they do not reflect it yet.
            Regenerating will overwrite any edits you have made.
          </p>
          <ButtonBase
            data-ui-fill="status-warning"
            type="button"
            onClick={() => void onGenerateNotes()}
            className="inline-flex flex-shrink-0 items-center gap-1.5 rounded-lg bg-status-warning-bg px-3 py-1.5 text-xs font-semibold text-status-warning-fg transition-colors hover:bg-status-warning-bg"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            Regenerate
          </ButtonBase>
          <ButtonBase
            type="button"
            onClick={() => setDismissed(true)}
            aria-label="Dismiss"
            className="flex-shrink-0 rounded-lg p-1 text-status-warning-fg transition-colors hover:bg-status-warning-bg"
          >
            <X className="h-4 w-4" />
          </ButtonBase>
        </div>
      )}
      <NotesOutputsView
        onPrimarySelected={setPrimarySelected}
        primaryContent={primaryContent}
        allowCreateOutput={hasTranscriptText}
        recordingId={recording.id}
        notes={notes}
        notesRevision={recording.transcript?.notes_revision}
        onNotesChange={changeNotes}
        onGenerateNotes={generateNotes}
        onCancelNotes={hasCancel ? cancelNotes : undefined}
        notesRunId={notesRunId}
        onFindAndReplace={findAndReplace}
        onUndo={undo}
        onRedo={redo}
        canUndo={canUndo}
        canRedo={canRedo}
        isGenerating={isGenerating}
        generatingStep={notesProgress}
        onExport={exportNotes}
        disableExport={!canExport}
        canGenerate={!setsReadOnly}
        readOnly={setsReadOnly}
      />
    </div>
  );
}
