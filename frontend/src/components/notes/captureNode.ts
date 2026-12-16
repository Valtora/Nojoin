import { Node } from "@tiptap/core";
import { ReactNodeViewRenderer } from "@tiptap/react";
import type { MarkdownNodeSpec } from "tiptap-markdown";

import { captureMarker, captureMarkerId } from "@/lib/notes/captureMarker";

import CaptureInNotes from "./CaptureInNotes";
import { CAPTURE } from "./captureMoves";

type MarkdownIt = Parameters<NonNullable<NonNullable<MarkdownNodeSpec["parse"]>["setup"]>>[0];

// tiptap-markdown calls `setup` before every parse, always on the same parser.
const taught = new WeakSet<MarkdownIt>();

/** Teaches the Markdown parser the marker line (`lib/notes/captureMarker.ts`). */
function parseCaptureMarkers(markdownit: MarkdownIt): void {
  if (taught.has(markdownit)) return;
  taught.add(markdownit);
  markdownit.block.ruler.before(
    // Ahead of indented code, so spaces before a marker never hide it.
    "code",
    CAPTURE,
    (state, startLine, _endLine, silent) => {
      // The whole line as written, so one that opens a list item or a quote
      // is text, as it is to the worker.
      const start = state.src.lastIndexOf("\n", state.bMarks[startLine] - 1) + 1;
      const noteId = captureMarkerId(state.src.slice(start, state.eMarks[startLine]));
      if (!noteId) return false;
      if (silent) return true;
      state.line = startLine + 1;
      const token = state.push(CAPTURE, "div", 0);
      token.meta = noteId;
      token.map = [startLine, state.line];
      return true;
    },
    // A marker ends the text, quote, list or table it directly follows.
    { alt: ["paragraph", "reference", "blockquote", "list"] },
  );
  markdownit.renderer.rules[CAPTURE] = (tokens, index) =>
    `<div data-capture="${tokens[index].meta}"></div>`;
}

const markdown: MarkdownNodeSpec = {
  serialize(state, node) {
    state.write(captureMarker(node.attrs.noteId));
    state.closeBlock(node);
  },
  parse: { setup: parseCaptureMarkers },
};

/**
 * An image capture placed in the meeting notes, stored as its marker line. It
 * holds only the id of its timeline note: the image, the caption and the time
 * are read from the note as it is shown (`CaptureInNotes`).
 */
export const CaptureNode = Node.create({
  name: CAPTURE,
  // A group of its own, so only `NotesDocument` takes one. Inside a list, a
  // quote or a table cell its marker would not have a line to itself.
  group: CAPTURE,
  atom: true,
  draggable: true,
  selectable: true,

  addAttributes() {
    return {
      noteId: {
        isRequired: true,
        renderHTML: ({ noteId }) => ({ "data-capture": noteId }),
      },
    };
  },

  parseHTML() {
    return [
      {
        tag: "div[data-capture]",
        getAttrs: (element) => {
          const noteId = captureMarkerId(captureMarker(element.dataset.capture ?? ""));
          return noteId ? { noteId } : false;
        },
      },
    ];
  },

  // What a copy pastes into another application; pasted into notes, the
  // attribute alone is read.
  renderHTML({ HTMLAttributes }) {
    return ["div", HTMLAttributes, "[Screen capture]"];
  },
  renderText: () => "[Screen capture]",

  addStorage: () => ({ markdown }),

  addNodeView() {
    return ReactNodeViewRenderer(CaptureInNotes);
  },
});

/** The notes' top level: ordinary blocks, with captures between them. */
export const NotesDocument = Node.create({
  name: "doc",
  topNode: true,
  content: `(block | ${CAPTURE})+`,
});
