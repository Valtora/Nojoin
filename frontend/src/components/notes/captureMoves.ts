import { closeHistory } from "@tiptap/pm/history";
import type { Node as ProseMirrorNode } from "@tiptap/pm/model";
import { NodeSelection, type EditorState, type Transaction } from "@tiptap/pm/state";

/** The node type of a capture placed in the meeting notes (`captureNode.ts`). */
export const CAPTURE = "capture";

export type MoveDirection = "up" | "down";

const isBlankParagraph = (node: ProseMirrorNode): boolean =>
  node.isTextblock && node.content.size === 0;

/**
 * The stretch of notes a capture passes when it moves one step: the nearest
 * block with something in it, and any blank lines before that. Null when
 * there is none, as at either end of the notes.
 */
function passedBy(
  doc: ProseMirrorNode,
  pos: number,
  direction: MoveDirection,
): { from: number; to: number } | null {
  const capture = doc.nodeAt(pos);
  const $pos = doc.resolve(pos);
  if (capture?.type.name !== CAPTURE || $pos.depth !== 0) return null;
  const step = direction === "up" ? -1 : 1;
  let size = 0;
  for (let index = $pos.index() + step; index >= 0 && index < doc.childCount; index += step) {
    const block = doc.child(index);
    size += block.nodeSize;
    if (isBlankParagraph(block)) continue;
    const after = pos + capture.nodeSize;
    return direction === "up" ? { from: pos - size, to: pos } : { from: after, to: after + size };
  }
  return null;
}

export const canMoveCapture = (
  doc: ProseMirrorNode,
  pos: number,
  direction: MoveDirection,
): boolean => passedBy(doc, pos, direction) !== null;

/** Moves the capture at `pos` past one block, as one step to undo. */
export function moveCapture(
  state: EditorState,
  pos: number,
  direction: MoveDirection,
): { transaction: Transaction; pos: number } | null {
  const passed = passedBy(state.doc, pos, direction);
  const capture = state.doc.nodeAt(pos);
  if (!passed || !capture) return null;
  const to = direction === "up" ? passed.from : passed.to - capture.nodeSize;
  const transaction = state.tr.delete(pos, pos + capture.nodeSize).insert(to, capture);
  transaction.setSelection(NodeSelection.create(transaction.doc, to));
  return { transaction: closeHistory(transaction), pos: to };
}
