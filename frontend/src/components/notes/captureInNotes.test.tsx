import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { Editor } from "@tiptap/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import RichTextEditor from "@/components/RichTextEditor";
import { captureMarker } from "@/lib/notes/captureMarker";
import { forgetNoteOutboxes } from "@/lib/notes/noteOutboxes";
import type { NoteEdits } from "@/lib/notes/useNoteEdits";
import { CAPTURE_MARKER_CASES } from "@/test/captureMarkerCases";
import type { NoteAttachment, TimelineNote } from "@/types";

import { NoteFilesProvider } from "./NoteFiles";

const ID = "7b0f2c1e-4a53-4d6f-9d0b-2f6f5f6a1c3d";
const OTHER = "c0a80101-0000-4000-8000-0123456789ab";
const MARKER = captureMarker(ID);
const NOTES = `## Summary\n\nAgreed.\n\n## Fees\n\nThey rose.\n\n${MARKER}\n\n- One\n- Two\n\nEnd.`;

const capture = (overrides: Partial<TimelineNote> = {}, file: Partial<NoteAttachment> = {}): TimelineNote => ({
  id: ID,
  recording_id: "r1",
  kind: "point",
  body: "Fees by quarter",
  anchor_ms: 754_000,
  revision: 1,
  attachment: {
    id: 7, title: "capture.png", file_type: "image/png", status: "PENDING",
    use_in_notes: false, readable: true, is_image: true, ...file,
  },
  created_at: "2026-10-24T10:00:00",
  updated_at: "2026-10-24T10:00:00",
  ...overrides,
});

const noteEdits = { apply: <N,>(notes: readonly N[]) => [...notes] } as unknown as NoteEdits;

function show(
  content: string,
  { notes = [capture()], editable = true }: { notes?: TimelineNote[] | null; editable?: boolean } = {},
) {
  const onChange = vi.fn<(content: string) => void>();
  const held: { editor: Editor | null } = { editor: null };
  const tree = (listed: TimelineNote[] | null, text: string) => (
    <NoteFilesProvider recordingId="r1" notes={listed} noteEdits={noteEdits}>
      <RichTextEditor
        content={text}
        editable={editable}
        onChange={onChange}
        onEditorReady={(editor) => { held.editor = editor; }}
      />
    </NoteFilesProvider>
  );
  const view = render(tree(notes, content));
  return {
    onChange,
    relist: (listed: TimelineNote[] | null) => view.rerender(tree(listed, content)),
    ready: async () => {
      await waitFor(() => expect(held.editor).not.toBeNull());
      await act(async () => {});
      return held.editor!;
    },
    markdown: () => (
      held.editor as unknown as { storage: { markdown: { getMarkdown(): string } } }
    ).storage.markdown.getMarkdown(),
  };
}

const shown = () => screen.findByTestId("capture-in-notes");
const press = async (name: string) => {
  await act(async () => {
    const button = screen.getByRole("button", { name });
    button.focus();
    fireEvent.click(button);
  });
  // The next frame, when focus follows a moved capture.
  await act(async () => { await new Promise((resolve) => requestAnimationFrame(() => resolve(null))); });
};

beforeEach(() => {
  forgetNoteOutboxes();
  // Undo scrolls to the caret, which jsdom cannot place.
  Range.prototype.getClientRects = () => [] as unknown as DOMRectList;
  Range.prototype.getBoundingClientRect = () => new DOMRect();
});

describe("a capture's marker in the editor", () => {
  it.each(CAPTURE_MARKER_CASES.notes)("reads notes as the worker does: $name", async ({ notes, ids }) => {
    const { ready, onChange, markdown } = show(notes);
    const editor = await ready();

    const placed: string[] = [];
    editor.state.doc.descendants((node) => {
      if (node.type.name === "capture") placed.push(node.attrs.noteId);
    });
    expect(placed).toEqual(ids);
    // Opening notes writes nothing, and the markers keep a line each.
    expect(onChange).not.toHaveBeenCalled();
    const lines = markdown().split("\n");
    for (const id of ids) expect(lines).toContain(captureMarker(id));
  });

  it.each(CAPTURE_MARKER_CASES.lines)("reads a line as the worker does: $name", async ({ line, id }) => {
    const { ready } = show(`Before.\n\n${line}\n\nAfter.`);
    const editor = await ready();

    const found = editor.state.doc.children.filter((node) => node.type.name === "capture");
    expect(found.map((node) => node.attrs.noteId)).toEqual(id ? [id] : []);
  });

  it("round trips notes around a marker without altering a byte", async () => {
    const { ready, markdown } = show(NOTES);
    await ready();

    expect(markdown().trim()).toBe(NOTES);
  });

  it.each([
    ["a list item", `- One\n\n  ${MARKER}\n\n- Two`],
    ["a table it follows", `| A |\n| --- |\n| b |\n${MARKER}`],
  ])("takes a marker out of %s, so it has a line to itself", async (_place, notes) => {
    const { ready, markdown } = show(notes);
    const editor = await ready();

    expect(editor.state.doc.children.map((node) => node.type.name)).toContain("capture");
    expect(markdown().split("\n")).toContain(MARKER);
  });

  it("leaves a marker in a quote as text, as the worker does", async () => {
    const { ready } = show(`> One\n>\n> ${MARKER}`);
    const editor = await ready();

    expect(editor.state.doc.children.map((node) => node.type.name)).not.toContain("capture");
    expect(editor.getText()).toContain(MARKER);
  });

  it("takes no capture from HTML whose id is not one", async () => {
    const { ready } = show(`Text.\n\n<div data-capture="../../documents/1"></div>`);
    const editor = await ready();

    expect(editor.getHTML()).not.toContain("data-capture");
  });
});

describe("a capture in the meeting notes", () => {
  it("shows the picture over the note's time and caption as they are now", async () => {
    const { relist } = show(NOTES);

    const figure = await shown();
    expect(figure.querySelector("img")).toHaveAttribute("src", expect.stringMatching(/\/documents\/7\/preview$/));
    expect(figure).toHaveTextContent("12:34Fees by quarter");

    relist([capture({ body: "Fees, corrected", anchor_ms: 760_000 })]);
    expect(await shown()).toHaveTextContent("12:40Fees, corrected");
  });

  it("opens the file viewer, in notes that are read-only too", async () => {
    show(NOTES, { editable: false });

    const figure = await shown();
    expect(within(figure).getAllByRole("button")).toHaveLength(1);
    fireEvent.click(within(figure).getByRole("button", { name: "Open the capture at 12:34: Fees by quarter" }));

    expect(await screen.findByRole("dialog")).toHaveTextContent("Fees by quarter");
  });

  it("says when its image cannot be shown, and keeps its caption", async () => {
    show(NOTES);

    const figure = await shown();
    fireEvent.error(figure.querySelector("img")!);

    expect(figure).toHaveTextContent("The image could not be shown.12:34Fees by quarter");
  });

  it.each([
    ["deleted", []],
    ["without its file", [capture({ attachment: null })]],
    ["holding another kind of file", [capture({}, { is_image: false })]],
  ] as const)("says a capture %s is gone, and leaves its marker in the notes", async (_state, notes) => {
    const { relist, onChange, markdown } = show(NOTES, { notes: null });
    expect(await shown()).toHaveTextContent("Loading capture…");

    relist([...notes]);

    expect(await shown()).toHaveTextContent("This capture is no longer available.");
    expect(onChange).not.toHaveBeenCalled();
    expect(markdown()).toContain(MARKER);
    // It can still be taken out.
    await press("Remove from the notes: this capture");
    expect(onChange).toHaveBeenLastCalledWith(expect.not.stringContaining("capture"));
  });
});

describe("moving a capture in the notes", () => {
  const at = "the capture at 12:34";

  it("moves past one block at a time, keeping focus on the button", async () => {
    const { ready, onChange } = show(NOTES);
    await ready();

    await press(`Move down: ${at}`);
    expect(onChange).toHaveBeenLastCalledWith(
      `## Summary\n\nAgreed.\n\n## Fees\n\nThey rose.\n\n- One\n- Two\n\n${MARKER}\n\nEnd.`,
    );
    expect(screen.getByRole("button", { name: `Move down: ${at}` })).toHaveFocus();

    // At the end there is nowhere further, so focus goes to the way back.
    await press(`Move down: ${at}`);
    expect(onChange.mock.lastCall![0].trim().endsWith(`End.\n\n${MARKER}`)).toBe(true);
    expect(screen.getByRole("button", { name: `Move down: ${at}` })).toBeDisabled();
    expect(screen.getByRole("button", { name: `Move up: ${at}` })).toHaveFocus();
  });

  it("stops at the top of the notes", async () => {
    show(`Agreed.\n\n${MARKER}`);
    await shown();

    await press(`Move up: ${at}`);

    expect(screen.getByRole("button", { name: `Move up: ${at}` })).toBeDisabled();
    expect(screen.getByRole("button", { name: `Move down: ${at}` })).toHaveFocus();
  });

  it("undoes each move and a removal, one at a time", async () => {
    const { ready, markdown } = show(NOTES);
    const editor = await ready();

    await press(`Move up: ${at}`);
    await press(`Move up: ${at}`);
    expect(markdown()).toContain(`${MARKER}\n\n## Fees`);
    await press(`Remove from the notes: ${at}`);
    expect(markdown()).not.toContain("capture");
    expect(editor.view.hasFocus()).toBe(true);

    act(() => void editor.commands.undo());
    expect(markdown()).toContain(`${MARKER}\n\n## Fees`);
    act(() => void editor.commands.undo());
    expect(markdown()).toContain(`## Fees\n\n${MARKER}\n\nThey rose.`);
    act(() => void editor.commands.undo());
    expect(markdown().trim()).toBe(NOTES);
  });

  it("takes undo and redo from the button a move leaves the focus on", async () => {
    const { ready, markdown } = show(NOTES);
    const editor = await ready();
    const key = (init: object) => act(() => void fireEvent.keyDown(document.activeElement!, init));

    await press(`Move up: ${at}`);
    key({ key: "a", ctrlKey: true });
    key({ key: "z" });
    expect(markdown()).toContain(`## Fees\n\n${MARKER}\n\nThey rose.`);

    key({ key: "z", ctrlKey: true });
    expect(markdown().trim()).toBe(NOTES);
    expect(editor.view.hasFocus()).toBe(true);

    const button = await screen.findByRole("button", { name: `Move up: ${at}` });
    act(() => button.focus());
    key({ key: "Z", metaKey: true, shiftKey: true });
    expect(markdown()).toContain(`## Fees\n\n${MARKER}\n\nThey rose.`);
  });

  it("is deleted from the keyboard once selected", async () => {
    const { ready, markdown } = show(NOTES);
    const editor = await ready();

    let pos = 0;
    editor.state.doc.forEach((node, offset) => { if (node.type.name === "capture") pos = offset; });
    act(() => void editor.chain().setNodeSelection(pos).deleteSelection().run());

    expect(markdown()).not.toContain("capture");
  });

  it("moves only the capture whose button is pressed", async () => {
    const second = captureMarker(OTHER);
    const { ready, markdown } = show(`One.\n\n${MARKER}\n\nTwo.\n\n${second}\n\nThree.`, {
      notes: [capture(), capture({ id: OTHER, anchor_ms: 60_000, body: "Second" })],
    });
    await ready();

    await press("Move up: the capture at 01:00");

    expect(markdown().trim()).toBe(`One.\n\n${MARKER}\n\n${second}\n\nTwo.\n\nThree.`);
  });
});
