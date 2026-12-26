import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act, fireEvent, render, screen } from "@testing-library/react";
import type { ComponentProps } from "react";

import NotesView from "./NotesView";
import { renderCounter } from "@/test/renderCounts";
import type { NotesSaveOutcome } from "@/lib/notesSave";

vi.mock("@/lib/api", () => ({
  getSettings: vi.fn().mockResolvedValue({}),
  listNotesTemplates: vi.fn().mockResolvedValue([]),
}));

// The editor is stubbed so a test can report any content as an editor update,
// and read the content NotesView last gave it. A test of the formatting tools,
// which wait for a ready editor, sets realEditor.on for the real one.
const realEditor = vi.hoisted(() => ({ on: false }));
let reportUpdate: (content: string) => void = () => {};
let editorContent: string | null = null;
vi.mock("./RichTextEditor", async (importOriginal) => {
  const { default: RichTextEditor } = await importOriginal<typeof import("./RichTextEditor")>();
  return {
    default: (props: ComponentProps<typeof RichTextEditor>) => {
      if (realEditor.on) return <RichTextEditor {...props} />;
      reportUpdate = props.onChange;
      editorContent = props.content;
      return null;
    },
  };
});

const NOTES = "## Summary\n\n- First point";

type OnNotesChange = ComponentProps<typeof NotesView>["onNotesChange"];

function renderNotes(onNotesChange: OnNotesChange, overrides: Partial<ComponentProps<typeof NotesView>> = {}) {
  return render(notesView(onNotesChange, overrides));
}

function notesView(onNotesChange: OnNotesChange, overrides: Partial<ComponentProps<typeof NotesView>> = {}) {
  return (
    <NotesView
      recordingId="r1"
      notes={NOTES}
      onNotesChange={onNotesChange}
      onGenerateNotes={vi.fn()}
      onFindAndReplace={vi.fn()}
      onUndo={vi.fn()}
      onRedo={vi.fn()}
      canUndo={false}
      canRedo={false}
      isGenerating={false}
      onExport={vi.fn()}
      {...overrides}
    />
  );
}

describe("NotesView autosave", () => {
  it("disables notes export independently of autosaving edits", () => {
    const onExport = vi.fn();
    const onNotesChange = vi.fn();
    renderNotes(onNotesChange, { disableExport: true, onExport });
    expect(screen.getByTitle("Export Notes")).toBeDisabled();
    fireEvent.click(screen.getByTitle("Export Notes"));
    expect(onExport).not.toHaveBeenCalled();
    act(() => {
      reportUpdate(`${NOTES}\n- Still editable`);
      vi.advanceTimersByTime(1100);
    });
    expect(onNotesChange).toHaveBeenCalledWith(`${NOTES}\n- Still editable`, expect.any(Function));
  });

  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("does not save an update that leaves the notes as saved", () => {
    const onNotesChange = vi.fn();
    renderNotes(onNotesChange);

    act(() => {
      reportUpdate(NOTES);
      vi.advanceTimersByTime(2000);
    });

    expect(onNotesChange).not.toHaveBeenCalled();
  });

  it("saves an edit once the debounce passes", () => {
    const onNotesChange = vi.fn();
    renderNotes(onNotesChange);

    act(() => {
      reportUpdate(`${NOTES}\n- Second point`);
      vi.advanceTimersByTime(1100);
    });

    expect(onNotesChange).toHaveBeenCalledWith(`${NOTES}\n- Second point`, expect.any(Function));
  });

  it("drops a pending edit that is undone before it saves", () => {
    const onNotesChange = vi.fn();
    renderNotes(onNotesChange);

    act(() => {
      reportUpdate(`${NOTES}\n- Typo`);
      vi.advanceTimersByTime(500);
      reportUpdate(NOTES);
      vi.advanceTimersByTime(2000);
    });

    expect(onNotesChange).not.toHaveBeenCalled();
  });

  // The editor's Markdown ends in a newline when the notes end with a table,
  // and the saved notes come back through the notes prop trimmed (#1074).
  const WITH_TABLE = `${NOTES}\n\n| Owner | Task |\n| --- | --- |\n| Alice Example | Book the room |\n`;

  it("keeps what was typed while a save was in flight when that save comes back", () => {
    const onNotesChange = vi.fn();
    const view = renderNotes(onNotesChange);

    act(() => {
      reportUpdate(WITH_TABLE);
      vi.advanceTimersByTime(1100);
    });
    expect(onNotesChange).toHaveBeenCalledWith(WITH_TABLE, expect.any(Function));
    const typed = WITH_TABLE.replace("Book the room", "Book the room for Friday");
    act(() => reportUpdate(typed));

    view.rerender(notesView(onNotesChange, { notes: WITH_TABLE }));

    expect(editorContent).toBe(typed);
  });

  it("still passes notes changed elsewhere to the editor", async () => {
    const onNotesChange = vi.fn();
    const view = renderNotes(onNotesChange);
    act(() => {
      reportUpdate(WITH_TABLE);
      vi.advanceTimersByTime(1100);
    });
    // The save has come back.
    await act(async () => {});

    view.rerender(notesView(onNotesChange, { notes: `${NOTES}\n- Added in another tab` }));

    expect(editorContent).toBe(`${NOTES}\n- Added in another tab`);
  });
});

describe("NotesView while notes generate", () => {
  it("shows the step a long meeting's notes are on in the generate button", () => {
    const step = "Combining notes, parts 1 to 3 of 9 (retrying a shorter answer)";
    renderNotes(vi.fn(), { isGenerating: true, generatingStep: step });

    const button = screen.getByRole("button", { name: step });
    // Cut short in the button when it does not fit, whole in the tooltip.
    expect(button).toHaveAttribute("title", step);
    expect(screen.queryByText("Generating...")).not.toBeInTheDocument();
    // Read out as a status, which is not drawn as a line of its own.
    expect(screen.getByRole("status")).toHaveTextContent(step);
    expect(screen.getByRole("status")).toHaveClass("sr-only");
  });

  it("reads Generating... until a step arrives", () => {
    renderNotes(vi.fn(), { isGenerating: true, generatingStep: null });

    expect(screen.getByRole("button", { name: "Generating..." })).toHaveAttribute("title", "Generating...");
    expect(screen.getByRole("status")).toHaveTextContent("");
  });

  it("redraws the generate button for a new step, and not for the rest of the toolbar", async () => {
    const props = {
      recordingId: "r1",
      notes: NOTES,
      onNotesChange: vi.fn(),
      onGenerateNotes: vi.fn(),
      onFindAndReplace: vi.fn(),
      onUndo: vi.fn(),
      onRedo: vi.fn(),
      canRedo: false,
      isGenerating: true,
      onExport: vi.fn(),
    };
    const view = render(<NotesView {...props} canUndo={false} generatingStep="Drafting notes, part 1 of 5" />);
    const counter = await renderCounter();
    try {
      await counter.take();
      view.rerender(<NotesView {...props} canUndo generatingStep="Drafting notes, part 1 of 5" />);
      const unrelated = await counter.take();
      view.rerender(<NotesView {...props} canUndo generatingStep="Drafting notes, part 2 of 5" />);
      const stepped = await counter.take();

      expect(unrelated("components/GenerateNotesButton.tsx", "GenerateNotesButton")).toBe(0);
      expect(stepped("components/GenerateNotesButton.tsx", "GenerateNotesButton")).toBe(1);
      expect(screen.getByRole("button", { name: "Drafting notes, part 2 of 5" })).toBeInTheDocument();
    } finally {
      await counter.stop();
    }
  });

  it("drops a step left over once the notes are no longer generating", () => {
    renderNotes(vi.fn(), { isGenerating: false, generatingStep: "Combining notes" });

    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });
});

describe("NotesView with someone else editing the same notes", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  const OTHERS = `${NOTES}\n- Bob's line`;
  const MINE = `${NOTES}\n- My line`;

  it("saves from the revision the text was edited from, not one a poll brought in meanwhile", async () => {
    let finishSave: (outcome: NotesSaveOutcome) => void = () => undefined;
    const bases: (string | undefined)[] = [];
    const onNotesChange = vi.fn((_notes: string, baseRevision: () => string | undefined) => {
      bases.push(baseRevision());
      return new Promise<NotesSaveOutcome>((resolve) => {
        finishSave = resolve;
      });
    });
    const view = renderNotes(onNotesChange, { notesRevision: "rev-a" });

    act(() => reportUpdate(MINE));
    // Bob's save reaches this tab's poll while the edit waits to be saved.
    view.rerender(notesView(onNotesChange, { notes: OTHERS, notesRevision: "rev-bob" }));
    expect(editorContent).toBe(MINE);

    act(() => {
      vi.advanceTimersByTime(1100);
    });
    expect(bases).toEqual(["rev-a"]);
    await act(async () => finishSave({ status: "saved", revision: "rev-mine" }));
  });

  it("holds the text until its save has ended, and drops it if the user takes their version", async () => {
    const ends: ((outcome: NotesSaveOutcome) => void)[] = [];
    const onNotesChange = vi.fn(
      () => new Promise<NotesSaveOutcome>((resolve) => { ends.push(resolve); }),
    );
    const view = renderNotes(onNotesChange, { notesRevision: "rev-a" });
    const type = (text: string) => act(() => {
      reportUpdate(text);
      vi.advanceTimersByTime(1100);
    });

    type(MINE);
    view.rerender(notesView(onNotesChange, { notes: OTHERS, notesRevision: "rev-bob" }));
    expect(editorContent).toBe(MINE);
    await act(async () => ends[0]({ status: "saved", revision: "rev-mine" }));

    type(`${MINE}, longer`);
    // Typed while the choice is open, and not sent yet when it is made.
    act(() => reportUpdate(`${MINE}, longer still`));
    view.rerender(notesView(onNotesChange, { notes: OTHERS, notesRevision: "rev-bob-2" }));
    await act(async () => ends[1]({ status: "theirs" }));
    act(() => { vi.advanceTimersByTime(1100); });

    expect(editorContent).toBe(OTHERS);
    expect(onNotesChange).toHaveBeenCalledTimes(2);
  });
});

describe("NotesView when something is refused", () => {
  it("saves refused text again once an edit comes back to it", async () => {
    vi.useFakeTimers();
    const onNotesChange = vi.fn(async (): Promise<NotesSaveOutcome> => ({ status: "failed" }));
    renderNotes(onNotesChange);
    const settle = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
    act(() => reportUpdate("Mine"));
    await settle(1100);

    act(() => reportUpdate("Mine too"));
    act(() => reportUpdate("Mine"));
    await settle(1100);

    expect(onNotesChange).toHaveBeenCalledTimes(2);
    vi.useRealTimers();
  });

  it.each(["after", "before"])("shows the saved notes when the user may only read them %s the refusal", async (when) => {
    vi.useFakeTimers();
    let refuse: () => void = () => undefined;
    const onNotesChange = vi.fn(() => new Promise<NotesSaveOutcome>((resolve) => {
      refuse = () => resolve({ status: "failed" });
    }));
    const view = renderNotes(onNotesChange);
    act(() => reportUpdate("Mine"));
    act(() => { vi.advanceTimersByTime(1100); });
    if (when === "after") await act(async () => refuse());
    expect(editorContent).toBe("Mine");

    view.rerender(notesView(onNotesChange, { readOnly: true }));
    if (when === "before") await act(async () => refuse());

    expect(editorContent).toBe(NOTES);
    vi.useRealTimers();
  });

  it("keeps the words of a replacement that was refused", async () => {
    const onFindAndReplace = vi.fn().mockResolvedValueOnce(false).mockResolvedValue(true);
    renderNotes(vi.fn(), { onFindAndReplace });
    fireEvent.click(screen.getByTitle("Find & Replace"));
    fireEvent.change(screen.getByPlaceholderText("Find..."), { target: { value: "First" } });
    fireEvent.change(screen.getByPlaceholderText("Replace..."), { target: { value: "Second" } });

    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Replace All" })); });
    expect(screen.getByPlaceholderText("Find...")).toHaveValue("First");
    expect(screen.getByPlaceholderText("Replace...")).toHaveValue("Second");

    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Replace All" })); });
    expect(screen.queryByPlaceholderText("Find...")).not.toBeInTheDocument();
  });
});

describe("NotesView on notes the caller can only read", () => {
  beforeEach(() => {
    realEditor.on = true;
  });

  afterEach(() => {
    realEditor.on = false;
  });

  // Each of these changes the notes. Search and export only read them.
  const EDITING_TOOLS = [
    "Bold", "Italic", "Underline", "Bullet List", "Numbered List", "Link", "Table",
    "Undo", "Redo", "Find & Replace",
  ];

  // NotesSection passes readOnly for a meeting shared to view. A shared
  // meeting its owner archived or put in the bin is one: the server shares it
  // to view until it comes back, so the page can turn read-only while an
  // editor has it open, as here (#1093).
  it("keeps only search and export once the notes are read-only", async () => {
    const view = renderNotes(vi.fn(), { canUndo: true, canRedo: true });
    // The formatting tools arrive with the ready editor.
    await screen.findByTitle("Bold");
    for (const tool of EDITING_TOOLS) expect(screen.getByTitle(tool)).toBeInTheDocument();
    fireEvent.click(screen.getByTitle("Find & Replace"));
    expect(screen.getByRole("button", { name: "Replace All" })).toBeInTheDocument();

    view.rerender(notesView(vi.fn(), { readOnly: true, canGenerate: false, canUndo: true, canRedo: true }));

    for (const tool of EDITING_TOOLS) expect(screen.queryByTitle(tool)).not.toBeInTheDocument();
    expect(screen.queryByPlaceholderText("Replace...")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Replace All" })).not.toBeInTheDocument();
    expect(screen.getByPlaceholderText("Find...")).toBeInTheDocument();
    expect(screen.getByTitle("Search")).toBeInTheDocument();
    expect(screen.getByTitle("Export Notes")).toBeEnabled();
    expect(screen.getByRole("textbox", { name: "Meeting notes" })).toHaveAttribute("aria-readonly", "true");
  });
});
