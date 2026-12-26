"use client";

import { useEffect, useId, useRef, useState } from "react";
import { Check, ChevronDown, ChevronUp, X } from "lucide-react";

import Button from "@/components/ui/Button";
import { noteFileTimeMs, noteFileWhere, useCaptureNote } from "@/components/notes/NoteFiles";
import { SurfaceBase } from "@/components/ui/SurfaceBase";
import { TOUCH_TARGET_HEIGHT } from "@/components/ui/touchTarget";
import { decideNotesProposal, notesConflictOf } from "@/lib/api";
import { cn } from "@/lib/cn";
import { getErrorMessage, getErrorStatus } from "@/lib/errors";
import { captureMarkerId } from "@/lib/notes/captureMarker";
import { useNotificationStore } from "@/lib/notificationStore";
import { useOnDepsChange } from "@/lib/useOnDepsChange";
import type {
  ChatMessage,
  NotesProposal,
  NotesProposalDecision,
  NotesProposalLine,
  RecordingId,
} from "@/types";

/** Lines shown before the reader asks for the rest. */
const PREVIEW_LINES = 8;

const LINE_KINDS: Record<
  NotesProposalLine["kind"],
  { sign: string; spoken: string; className: string }
> = {
  same: { sign: "", spoken: "", className: "text-contrast-helper" },
  removed: { sign: "−", spoken: "Removed: ", className: "bg-status-danger-bg text-status-danger-fg" },
  added: { sign: "+", spoken: "Added: ", className: "bg-status-success-bg text-status-success-fg" },
};

const counted = (count: number) => `${count} ${count === 1 ? "line" : "lines"}`;

/** What the panel says about a proposal: its title, and a line by the choice. */
function proposalWords(
  proposal: NotesProposal,
  { outOfDate, canEdit, notesBusy }: { outOfDate: boolean; canEdit: boolean; notesBusy?: string | null },
): [title: string, detail: string] {
  if (proposal.status === "accepted") {
    return ["Proposed notes, accepted", "They are saved as the meeting notes."];
  }
  if (proposal.status === "dismissed") {
    return ["Proposed notes, dismissed", "The meeting notes were not changed."];
  }
  if (!canEdit) {
    return ["Proposed notes, not saved", "You can no longer change this meeting's notes, so these cannot be accepted."];
  }
  if (outOfDate) {
    return [
      "Proposed notes, out of date",
      "The meeting notes have changed since these were proposed, so these cannot be accepted. Ask again to change the current notes.",
    ];
  }
  if (notesBusy) return ["Proposed notes, not saved", `${notesBusy}, so these cannot be accepted yet.`];
  return ["Proposed notes, not saved", "Nothing is saved until you accept."];
}

/** The first `limit` lines of the changes, still by place. */
function firstLines(changes: NotesProposalLine[][], limit: number): NotesProposalLine[][] {
  const shown: NotesProposalLine[][] = [];
  let left = limit;
  for (const lines of changes) {
    if (left <= 0) break;
    shown.push(lines.slice(0, left));
    left -= lines.length;
  }
  return shown;
}

/** A capture's line, by its time and caption where the page has its note. */
function CaptureName({ noteId }: { noteId: string }) {
  const note = useCaptureNote(noteId);
  if (!note) return "Screen capture";
  return `Screen capture ${noteFileWhere(note, noteFileTimeMs(note)).place}: ${note.body}`;
}

/** What a line of the notes says, with what it would not show by itself put in words. */
function LineText({ kind, text }: NotesProposalLine) {
  const noteId = captureMarkerId(text);
  if (noteId) return <CaptureName noteId={noteId} />;
  if (!text) return <>{"\u00a0"}<span className="sr-only">empty line</span></>;
  // Markdown breaks a line that ends with two spaces.
  const breaks = kind !== "same" && text.endsWith("  ");
  return <>{text}{breaks && <><span aria-hidden="true">↵</span><span className="sr-only">line break</span></>}</>;
}

/** Each place that changes, with a rule between one and the next. */
function ChangedLines({ id, changes, limit }: { id: string; changes: NotesProposalLine[][]; limit: number }) {
  return (
    <div id={id} className="border-y border-surface-border font-mono text-xs leading-relaxed">
      {firstLines(changes, limit).map((lines, place) => (
        <ul
          key={place}
          aria-label={`Change ${place + 1} of ${changes.length}`}
          className={cn(place > 0 && "border-t border-dashed border-control-border")}
        >
          {lines.map(({ kind, text }, index) => {
            const { sign, spoken, className } = LINE_KINDS[kind];
            return (
              <li key={index} className={cn("flex gap-2 px-3 py-0.5", className)}>
                <span aria-hidden="true" className="w-2 shrink-0 select-none">{sign}</span>
                <span className="min-w-0 whitespace-pre-wrap break-words">
                  {spoken && <span className="sr-only">{spoken}</span>}
                  <LineText kind={kind} text={text} />
                </span>
              </li>
            );
          })}
        </ul>
      ))}
    </div>
  );
}

/**
 * New meeting notes that a chat answer proposes: what would change, and the
 * choice to save them or not. Nothing is saved until Accept, which the server
 * refuses once the notes are no longer those the proposal was written from.
 */
export default function ChatNotesProposal({
  recordingId,
  messageId,
  proposal,
  canEdit,
  notesBusy,
  notesRevision,
  onDecided,
  onNotesUpdate,
  onExpand,
}: {
  recordingId: RecordingId;
  messageId: number;
  proposal: NotesProposal;
  canEdit: boolean;
  /** Why no notes can be saved for now, as the start of a sentence. */
  notesBusy?: string | null;
  /** The revision of the notes the page shows. */
  notesRevision?: string;
  onDecided: (message: ChatMessage) => void;
  /** Reads the meeting again, for the notes as they are now. */
  onNotesUpdate?: () => unknown;
  /** The panel is about to grow where the reader is. */
  onExpand?: () => void;
}) {
  const ids = useId();
  const sectionRef = useRef<HTMLElement>(null);
  const { addNotification } = useNotificationStore();
  const [expanded, setExpanded] = useState(false);
  const [deciding, setDeciding] = useState<NotesProposalDecision | null>(null);
  // The server refused it while the page still showed the older notes.
  const [refused, setRefused] = useState(false);
  useOnDepsChange([notesRevision], () => setRefused(false));

  const pending = proposal.status === "pending";
  const outOfDate =
    refused || (notesRevision !== undefined && notesRevision !== proposal.base_revision);
  const changes = proposal.changes ?? [];
  const lines = changes.flat();
  const count = (kind: NotesProposalLine["kind"]) => lines.filter((line) => line.kind === kind).length;
  const unseen = expanded ? 0 : lines.slice(PREVIEW_LINES).filter((line) => line.kind !== "same").length;
  const [title, detail] = proposalWords(proposal, { outOfDate, canEdit, notesBusy });

  // The button pressed can go with the choice, and focus with it.
  const chose = useRef(false);
  useEffect(() => {
    if (deciding !== null || !chose.current) return;
    chose.current = false;
    if (document.activeElement === document.body) sectionRef.current?.focus();
  }, [deciding]);

  const decide = async (decision: NotesProposalDecision) => {
    setDeciding(decision);
    chose.current = true;
    try {
      onDecided(await decideNotesProposal(recordingId, messageId, decision));
    } catch (error: unknown) {
      if (notesConflictOf(error)) {
        setRefused(true);
      } else {
        console.error("Failed to decide on the proposed notes:", error);
        addNotification({
          type: "error",
          // The API's detail for a level that is too low is a code.
          message: getErrorStatus(error) === 403
            ? "You can no longer change this meeting's notes."
            : getErrorMessage(error, `Could not ${decision} the proposed notes.`),
        });
      }
    }
    if (decision === "accept") await onNotesUpdate?.();
    setDeciding(null);
  };

  return (
    <SurfaceBase
      as="section"
      ref={sectionRef}
      tabIndex={-1}
      data-ui-fill="card"
      data-ui-border="full"
      kind="card"
      aria-labelledby={`${ids}title`}
      aria-describedby={`${ids}detail`}
      className="overflow-hidden rounded-surface-panel border border-surface-border bg-surface-card text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus-ring"
    >
      <h3 id={`${ids}title`} className="flex items-center gap-1.5 px-3 pt-2 text-sm font-semibold">
        {proposal.status === "accepted" && <Check aria-hidden="true" className="h-4 w-4 shrink-0 text-status-success-fg" />}
        {proposal.status === "dismissed" && <X aria-hidden="true" className="h-4 w-4 shrink-0 text-contrast-icon-muted" />}
        {title}
      </h3>
      {pending && (
        <>
          <p className="px-3 pb-2 text-xs text-contrast-helper">
            {counted(count("added"))} added, {count("removed")} removed
          </p>
          <ChangedLines id={`${ids}changes`} changes={changes} limit={expanded ? lines.length : PREVIEW_LINES} />
          {lines.length > PREVIEW_LINES && (
            <Button
              variant="ghost"
              size="sm"
              fullWidth
              className={cn(TOUCH_TARGET_HEIGHT, "rounded-none")}
              aria-expanded={expanded}
              aria-controls={`${ids}changes`}
              iconRight={expanded ? <ChevronUp aria-hidden="true" className="h-3.5 w-3.5" /> : <ChevronDown aria-hidden="true" className="h-3.5 w-3.5" />}
              onClick={() => {
                onExpand?.();
                setExpanded(!expanded);
              }}
            >
              {expanded ? "Show less" : `Show all ${counted(lines.length)}`}
            </Button>
          )}
        </>
      )}
      {/* By the buttons, where a long proposal's reader is when they choose. */}
      <p id={`${ids}detail`} className={cn("px-3 pb-2 text-xs text-contrast-helper", pending && "pt-2")}>
        {pending && unseen > 0 && `${unseen} more changed ${unseen === 1 ? "line is" : "lines are"} not shown. `}{detail}
      </p>
      {pending && (
        <div className="flex flex-wrap items-center gap-2 px-3 pb-3">
          {canEdit && !outOfDate && !notesBusy && (
            <Button
              variant="primary"
              size="sm"
              className={TOUCH_TARGET_HEIGHT}
              loading={deciding === "accept"}
              disabled={deciding !== null}
              onClick={() => void decide("accept")}
            >
              Accept
            </Button>
          )}
          <Button
            size="sm"
            className={TOUCH_TARGET_HEIGHT}
            loading={deciding === "dismiss"}
            disabled={deciding !== null}
            onClick={() => void decide("dismiss")}
          >
            Dismiss
          </Button>
        </div>
      )}
    </SurfaceBase>
  );
}
