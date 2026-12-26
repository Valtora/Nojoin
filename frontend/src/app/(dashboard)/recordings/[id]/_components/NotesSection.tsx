"use client";

import type { NotesSaveOutcome } from "@/lib/notesSave";
import { ButtonBase } from "@/components/ui/nativeBases";
import { memo, useState } from "react";
import { AlertCircle, FileText, Loader2, RefreshCw, X } from "lucide-react";

import NotesView from "@/components/NotesView";
import RichTextEditor from "@/components/RichTextEditor";
import NotesGenerationControl from "@/components/NotesGenerationControl";
import { canEditRecording } from "@/lib/sharing/access";
import { NOTES_FAILED_FOR_VIEWERS } from "@/lib/transcriptErrors";
import type { Recording } from "@/types";

const ReadOnlyNotes = memo(RichTextEditor);
const ignoreChange = () => undefined;

interface NotesSectionProps {
  active: boolean;
  recording: Recording;
  canExport?: boolean;
  inFlight?: boolean;
  /** Notes typed here that are not saved yet, or null (`useWaitingNotesSave`). */
  waitingNotes?: string | null;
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
  ) => void | Promise<void | boolean>;
  onUndo: () => void;
  onRedo: () => void;
  onExport: () => void;
}

const DOCUMENTS_CHANGED =
  "A document or capture was added, a capture was removed, or a note's file was turned on or off for the notes, after these notes were written, so they do not reflect it yet.";
const BACKGROUND_CHANGED =
  "Speakers or lines were moved to or back from the background after these notes were written, so they do not reflect it yet.";
const BOTH_CHANGED =
  "Documents and background speakers or lines changed after these notes were written, so they do not reflect them yet.";

/** Why the generated notes are out of date, or null while they are current. */
function staleNotesReason(recording: Recording): string | null {
  const documents = !!recording.transcript?.notes_stale_documents;
  const background = !!recording.transcript?.notes_stale_background;
  if (documents && background) return BOTH_CHANGED;
  if (documents) return DOCUMENTS_CHANGED;
  return background ? BACKGROUND_CHANGED : null;
}

/** What the notes are doing, for someone viewing, or null when nothing needs saying. */
function notesLineForViewer(
  recording: Recording,
  isGenerating: boolean,
  inFlight: boolean,
): string | null {
  if (isGenerating) return recording.transcript?.notes_progress ?? "Generating notes...";
  // While the meeting processes, its notes are still to come.
  return !inFlight && recording.transcript?.notes_status === "error"
    ? NOTES_FAILED_FOR_VIEWERS
    : null;
}

export default function NotesSection({
  active,
  recording,
  canExport = true,
  inFlight = false,
  waitingNotes = null,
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
  // not a task, and it reappears on reload while the notes remain stale. A
  // new reason brings it back.
  const staleReason = staleNotesReason(recording);
  const [dismissedReason, setDismissedReason] = useState<string | null>(null);
  // Processing takes the editor away. It comes back once typed notes that were
  // waiting are saved: edits to the older notes would take their place.
  const [editorGone, setEditorGone] = useState(inFlight);
  const readOnly = inFlight || (editorGone && waitingNotes !== null);
  if (editorGone !== readOnly) setEditorGone(readOnly);
  const shownNotes = waitingNotes ?? recording.transcript?.notes;
  // Editors generate notes too, on their own AI settings.
  const canGenerate = canEditRecording(recording);
  const viewerLine = canGenerate ? null : notesLineForViewer(recording, isGenerating, inFlight);
  const showStaleBanner =
    canGenerate &&
    !inFlight &&
    !isGenerating &&
    staleReason !== null &&
    dismissedReason !== staleReason &&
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
            {staleReason} Regenerating will overwrite any edits you have made.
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
            onClick={() => setDismissedReason(staleReason)}
            aria-label="Dismiss"
            className="flex-shrink-0 rounded-lg p-1 text-status-warning-fg transition-colors hover:bg-status-warning-bg"
          >
            <X className="h-4 w-4" />
          </ButtonBase>
        </div>
      )}
      {/* Someone viewing has no Generate button to read the step from, so it is
          a line here, and so is a failure they cannot retry. The region stays
          mounted, so a screen reader hears the line appear as well as change. */}
      {!canGenerate && (
        <div role="status">
          {viewerLine && (
            <p className="flex items-start gap-2 border-b border-control-border px-3 py-3 text-sm text-contrast-helper md:px-6">
              {isGenerating ? (
                <Loader2 aria-hidden="true" className="mt-0.5 h-4 w-4 flex-shrink-0 animate-spin" />
              ) : (
                <AlertCircle aria-hidden="true" className="mt-0.5 h-4 w-4 flex-shrink-0" />
              )}
              <span className="min-w-0 break-words">{viewerLine}</span>
            </p>
          )}
        </div>
      )}
      {readOnly ? <>
        {canGenerate && (recording.transcript?.transcript_status === "completed" ||
          (recording.transcript?.notes_status === "generating" && recording.transcript.notes_run_id)) &&
          <div className="flex justify-end border-b border-control-border px-3 py-3 md:px-6">
            <NotesGenerationControl label={recording.transcript?.notes?.trim() ? "Regenerate Notes" : "Generate Notes"}
              isGenerating={isGenerating} step={recording.transcript?.notes_progress ?? null}
              notesRunId={recording.transcript?.notes_run_id} onGenerate={onGenerateNotes} onCancel={onCancelNotes} />
          </div>}
        {/* A reprocess or a retry keeps the notes until it writes new ones, on
            every recording (NOTES_KEPT_ON_REQUEUE in
            backend/utils/reprocess_publication.py). */}
        {shownNotes ?
          <ReadOnlyNotes content={shownNotes} editable={false} onChange={ignoreChange} /> :
          <p className="m-auto p-6 text-center text-sm text-contrast-helper">Meeting notes will be available once processing finishes. Add your own notes beneath the transcript.</p>}
      </> : <NotesView
        recordingId={recording.id}
        notes={recording.transcript?.notes || null}
        notesRevision={recording.transcript?.notes_revision}
        onNotesChange={onNotesChange}
        onGenerateNotes={onGenerateNotes}
        onCancelNotes={onCancelNotes}
        notesRunId={recording.transcript?.notes_run_id}
        onFindAndReplace={onFindAndReplace}
        onUndo={onUndo}
        onRedo={onRedo}
        canUndo={canUndo}
        canRedo={canRedo}
        isGenerating={isGenerating}
        generatingStep={recording.transcript?.notes_progress}
        onExport={onExport}
        disableExport={!canExport}
        canGenerate={canGenerate}
        readOnly={!canGenerate}
      />}
    </div>
  );
}
