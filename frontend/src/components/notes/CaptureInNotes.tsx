"use client";

import { createContext, useContext, useState, type KeyboardEvent, type MouseEvent } from "react";
import { closeHistory } from "@tiptap/pm/history";
import { NodeViewWrapper, useEditorState, type NodeViewProps } from "@tiptap/react";
import { ArrowDown, ArrowUp, ImageOff, X } from "lucide-react";

import { documentPreviewUrl } from "@/lib/api";
import { cn } from "@/lib/cn";

import IconButton from "../ui/IconButton";
import { ButtonBase } from "../ui/nativeBases";
import { SurfaceBase } from "../ui/SurfaceBase";
import { TOUCH_TARGET_SQUARE } from "../ui/touchTarget";
import { canMoveCapture, moveCapture, type MoveDirection } from "./captureMoves";
import { noteFileTimeMs, noteFileWhere, useCaptureNote, useOpenNoteFile } from "./NoteFiles";

/** Whether the notes around a capture can be edited, set by `RichTextEditor`. */
export const NotesEditableContext = createContext(false);

const MOVES = [
  { direction: "up", label: "Move up", Icon: ArrowUp },
  { direction: "down", label: "Move down", Icon: ArrowDown },
] as const;

/**
 * An image capture where the meeting notes place it: its picture, which opens
 * the file viewer, over its note's time and caption as they are now. In notes
 * being edited it can be dragged, and has buttons to move it or take it out.
 */
export default function CaptureInNotes({ editor, node, getPos, selected }: NodeViewProps) {
  const noteId = String(node.attrs.noteId);
  const note = useCaptureNote(noteId);
  const openFile = useOpenNoteFile();
  const editable = useContext(NotesEditableContext);
  const [failedId, setFailedId] = useState<number | null>(null);
  const moves = useEditorState({
    editor,
    selector: () => {
      const pos = getPos();
      const can = (direction: MoveDirection) =>
        pos !== undefined && canMoveCapture(editor.state.doc, pos, direction);
      return { up: can("up"), down: can("down") };
    },
  });

  const file = note?.attachment ?? null;
  const where = note ? noteFileWhere(note, noteFileTimeMs(note)) : null;
  const name = where ? `the capture ${where.place}` : "this capture";

  const move = (direction: MoveDirection) => {
    const pos = getPos();
    const moved = pos === undefined ? null : moveCapture(editor.state, pos, direction);
    if (!moved) return;
    editor.view.dispatch(moved.transaction.scrollIntoView());
    // Moving can redraw the capture, which takes the pressed button's focus
    // with it. At an end of the notes the button is off, so focus goes to the
    // other one.
    const next = canMoveCapture(editor.state.doc, moved.pos, direction)
      ? direction
      : direction === "up"
        ? "down"
        : "up";
    requestAnimationFrame(() => {
      if (editor.isDestroyed) return;
      const capture = editor.view.nodeDOM(moved.pos);
      if (capture instanceof HTMLElement) {
        capture.querySelector<HTMLElement>(`[data-move="${next}"]`)?.focus();
      }
    });
  };

  const remove = (event: MouseEvent) => {
    const pos = getPos();
    if (pos === undefined) return;
    const { tr } = editor.state;
    editor.view.dispatch(closeHistory(tr.delete(pos, pos + node.nodeSize)));
    // Back to the text, where undo brings it back. A tap leaves focus alone:
    // it would open the on-screen keyboard.
    const touched = (event.nativeEvent as PointerEvent).pointerType === "touch";
    if (!touched) editor.view.focus();
  };

  // The editor ignores keys pressed on a button inside it, undo among them.
  const undoOrRedo = (event: KeyboardEvent) => {
    if (!editable || event.altKey || !(event.ctrlKey || event.metaKey)) return;
    const key = event.key.toLowerCase();
    const redo = key === "y" || (key === "z" && event.shiftKey);
    if (key !== "z" && !redo) return;
    event.preventDefault();
    if (redo) editor.commands.redo();
    else editor.commands.undo();
    // This may have redrawn the capture, and its button with it. From the text
    // the next press goes to the editor.
    editor.view.focus();
  };

  return (
    <NodeViewWrapper
      as="figure"
      onKeyDown={undoOrRedo}
      data-drag-handle={editable ? "" : undefined}
      data-testid="capture-in-notes"
      className="not-prose group/capture my-5 max-w-full"
    >
      {note && file ? (
        <ButtonBase
          type="button"
          data-ui-fill="inset"
          onClick={(event) => openFile?.(noteId, event.currentTarget)}
          aria-label={`Open ${name}: ${note.body}`}
          className={cn(
            "flex max-w-full overflow-hidden rounded-md border bg-surface-inset transition-colors hover:border-action-border",
            "focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus-ring",
            selected ? "border-action-border outline-2 outline-focus-ring" : "border-surface-border",
          )}
        >
          {failedId === file.id ? (
            <span className="flex items-center gap-2 px-4 py-6 text-sm text-contrast-helper">
              <ImageOff aria-hidden="true" className="h-5 w-5 shrink-0" />
              The image could not be shown.
            </span>
          ) : (
            // From the API, which next/image would proxy. Not draggable on its
            // own, so that a drag takes the capture.
            // eslint-disable-next-line @next/next/no-img-element
            <img
              src={documentPreviewUrl(file.id)}
              alt=""
              loading="lazy"
              draggable={false}
              onError={() => setFailedId(file.id)}
              className="max-h-96 w-auto max-w-full"
            />
          )}
        </ButtonBase>
      ) : (
        <SurfaceBase
          kind="inset"
          data-ui-fill="inset"
          data-ui-border="full"
          className={cn(
            "flex items-center gap-2 rounded-md border bg-surface-inset px-4 py-3 text-sm text-contrast-helper",
            selected ? "border-action-border outline-2 outline-focus-ring" : "border-surface-border",
          )}
        >
          <ImageOff aria-hidden="true" className="h-5 w-5 shrink-0" />
          {note === undefined ? "Loading capture…" : "This capture is no longer available."}
        </SurfaceBase>
      )}
      <figcaption className="mt-1.5 flex items-center gap-2 text-sm">
        <span className="min-w-0 flex-1 break-words">
          {note && where ? (
            <>
              <span
                className={cn(
                  "mr-2 text-xs text-contrast-helper",
                  noteFileTimeMs(note) !== null && "font-mono tabular-nums",
                )}
              >
                {where.label}
              </span>
              <span className="whitespace-pre-wrap text-foreground">{note.body}</span>
            </>
          ) : null}
        </span>
        {editable ? (
          <span
            className={cn(
              "flex shrink-0 gap-1 transition-opacity duration-150",
              !selected &&
                "opacity-0 group-hover/capture:opacity-100 group-focus-within/capture:opacity-100 pointer-coarse:opacity-100",
            )}
          >
            {MOVES.map(({ direction, label, Icon }) => (
              <IconButton
                key={direction}
                size="sm"
                data-move={direction}
                disabled={!moves[direction]}
                onClick={() => move(direction)}
                aria-label={`${label}: ${name}`}
                title={label}
                icon={<Icon aria-hidden="true" />}
                className={TOUCH_TARGET_SQUARE}
              />
            ))}
            <IconButton
              size="sm"
              onClick={remove}
              aria-label={`Remove from the notes: ${name}`}
              title="Remove from the notes"
              icon={<X aria-hidden="true" />}
              className={TOUCH_TARGET_SQUARE}
            />
          </span>
        ) : null}
      </figcaption>
    </NodeViewWrapper>
  );
}
