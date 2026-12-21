import { fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { forgetNoteOutboxes, noteOutboxFor } from "@/lib/notes/noteOutboxes";
import type { NoteEdits } from "@/lib/notes/useNoteEdits";
import { useNotificationStore } from "@/lib/notificationStore";
import { coded, NO_ANSWER, resetNotesServer, server } from "@/test/fakeNotesServer";
import type { NoteAttachment, NoteFileRemoval, RecordingAccess, TimelineNote } from "@/types";

const setNoteFileUseInNotes = vi.fn(async () => ({}));
const removeNoteFile = vi.fn<(recordingId: string, noteId: string) => Promise<NoteFileRemoval>>(
  async () => ({ note: null }),
);

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  ...(await import("@/test/fakeNotesServer")).fakeNotesApi,
  setNoteFileUseInNotes: (...args: unknown[]) => setNoteFileUseInNotes(...(args as [])),
  removeNoteFile: (recordingId: string, noteId: string) => removeNoteFile(recordingId, noteId),
}));

const { default: CapturesGallery } = await import("./CapturesGallery");
const { NoteFile, NoteFilesProvider, removalQuestion, useOpenNoteFile } = await import(
  "./NoteFiles"
);
const { default: RecordingUnsavedNotes } = await import("./RecordingUnsavedNotes");

const RECORDING = "rec-1";

const file = (overrides: Partial<NoteAttachment> = {}): NoteAttachment => ({
  id: 7,
  title: "screen-capture.png",
  file_type: "image/png",
  status: "PENDING",
  use_in_notes: false,
  readable: true,
  is_image: true,
  ...overrides,
});

const note = (id: string, anchorMs: number, attachment: NoteAttachment | null): TimelineNote => ({
  id,
  recording_id: RECORDING,
  kind: "point",
  body: `Note ${id}`,
  anchor_ms: anchorMs,
  revision: 1,
  attachment,
  created_at: "2026-10-24T10:00:00",
  updated_at: "2026-10-24T10:00:00",
});

const noteEdits = { apply: <N,>(notes: readonly N[]) => [...notes] } as unknown as NoteEdits;

const lastNotice = () => useNotificationStore.getState().activeNotifications.at(-1)?.message;

/** The viewer for one note, opened, with the page's refresh and Play. */
const openViewer = async (
  shown: TimelineNote,
  { onChanged = vi.fn(), onPlay, access }: {
    onChanged?: () => void; onPlay?: (s: number) => void; access?: RecordingAccess;
  } = {},
) => {
  const Opener = () => {
    const open = useOpenNoteFile();
    return <button onClick={() => open?.(shown.id)}>Open</button>;
  };
  render(
    <NoteFilesProvider
      recordingId={RECORDING}
      access={access}
      notes={[shown]}
      noteEdits={noteEdits}
      onChanged={onChanged}
      onPlay={onPlay}
    >
      <Opener />
    </NoteFilesProvider>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Open" }));
  return screen.findByRole("dialog");
};

describe("a note's file", () => {
  beforeEach(() => {
    resetNotesServer();
    setNoteFileUseInNotes.mockClear();
    removeNoteFile.mockReset();
    removeNoteFile.mockResolvedValue({ note: null });
    useNotificationStore.setState({ activeNotifications: [] });
  });
  afterEach(() => forgetNoteOutboxes());

  it("opens the viewer from the Captures tab, whose switch turns it on for the notes", async () => {
    const onChanged = vi.fn();
    const notes = [
      note("late", 90_000, file({ id: 8, title: "plan.pdf", is_image: false })),
      note("plain", 30_000, null),
      note("early", 65_000, file()),
    ];
    render(
      <NoteFilesProvider
        recordingId={RECORDING}
        notes={notes}
        noteEdits={noteEdits}
        onChanged={onChanged}
      >
        <CapturesGallery
          recordingId={RECORDING}
          timelineNotes={notes}
          segments={[]}
          noteEdits={noteEdits}
        />
      </NoteFilesProvider>,
    );

    expect(screen.getByTestId("captures-gallery")).toHaveAttribute("data-ui", "surface");
    expect(screen.getByTestId("captures-gallery")).toHaveAttribute("data-ui-surface", "pane");
    const items = screen.getAllByTestId("capture-item");
    expect(items.map((item) => within(item).getAllByRole("button")[1].textContent)).toEqual([
      "01:05",
      "01:30",
    ]);
    fireEvent.click(screen.getByRole("button", { name: "Open screen-capture.png, on the note at 01:05" }));
    const viewer = await screen.findByRole("dialog");
    const preview = within(viewer).getByRole("img").parentElement;
    expect(preview?.tagName).toBe("DIV");
    expect(preview).toHaveAttribute("data-ui", "surface");
    expect(preview).toHaveAttribute("data-ui-surface", "inset");
    expect(viewer).toHaveTextContent("Off: the AI doesn't read this image. Meeting notes written from now on still show it.");
    fireEvent.click(within(viewer).getByRole("switch"));

    await vi.waitFor(() => expect(onChanged).toHaveBeenCalled());
    expect(setNoteFileUseInNotes).toHaveBeenCalledWith(RECORDING, "early", true);
  });

  it("says an image added while recording is read once the meeting stops", async () => {
    const viewer = await openViewer(
      note("still", 65_000, file({ use_in_notes: true, awaits_stop: true })),
    );

    expect(viewer).toHaveTextContent("On: Nojoin reads it once the meeting stops.");
    expect(viewer).not.toHaveTextContent("Being read");
    expect(viewer).toHaveTextContent("Images start on.");
  });

  // Both routes need edit access, so the server refuses anyone who can only view (#1270).
  it.each([
    { access: "owner", edits: true },
    { access: "edit", edits: true },
    { access: "view", edits: false },
  ] as const)("offers Use in notes and Remove to $access access only if it can edit", async ({ access, edits }) => {
    const viewer = await openViewer(note("still", 65_000, file()), { access, onPlay: vi.fn() });

    expect(within(viewer).queryByRole("switch") !== null).toBe(edits);
    expect(within(viewer).queryByText("Use in notes") !== null).toBe(edits);
    expect(within(viewer).queryByRole("button", { name: "Remove" }) !== null).toBe(edits);
    // The file, its picture, its download and its moment stay for everyone.
    expect(within(viewer).getByRole("img")).toHaveAttribute("alt", "screen-capture.png, on the note at 01:05");
    expect(viewer).toHaveTextContent("Off: the AI doesn't read this image.");
    expect(within(viewer).getByRole("button", { name: "Download" })).toBeEnabled();
    expect(within(viewer).getByRole("button", { name: "Play from 01:05" })).toBeEnabled();
  });

  it("tells only someone with the switch to turn a file off before the meeting stops", async () => {
    const viewer = await openViewer(
      note("still", 65_000, file({ use_in_notes: true, awaits_stop: true })),
      { access: "view" },
    );

    expect(viewer).toHaveTextContent("On: Nojoin reads it once the meeting stops.");
    expect(viewer).not.toHaveTextContent("Turn it off");
  });

  it.each([
    ["edit", "Not a PNG file.", "Couldn't be read: Not a PNG file."],
    ["view", "This file could not be read.", "Couldn't be read."],
  ] as const)("says why a file couldn't be read to someone who can %s it", async (access, reason, line) => {
    const viewer = await openViewer(
      note("still", 65_000, file({ status: "ERROR", use_in_notes: true, error_message: reason })),
      { access },
    );

    expect(viewer).toHaveTextContent(line);
    if (access === "view") expect(viewer).not.toHaveTextContent(reason);
  });

  it("drops an open question about removing the file once the caller can only view", async () => {
    const shown = note("still", 65_000, file());
    const Opener = () => {
      const open = useOpenNoteFile();
      return <button onClick={() => open?.(shown.id)}>Open</button>;
    };
    const page = (access: RecordingAccess) => (
      <NoteFilesProvider recordingId={RECORDING} access={access} notes={[shown]} noteEdits={noteEdits}>
        <Opener />
      </NoteFilesProvider>
    );
    const view = render(page("edit"));
    fireEvent.click(screen.getByRole("button", { name: "Open" }));
    fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Remove" }));
    expect(screen.getByTestId("note-file-remove-confirm")).toBeInTheDocument();

    // The owner archived the meeting, which leaves its editors only reading it.
    view.rerender(page("view"));

    const viewer = screen.getByRole("dialog");
    expect(within(viewer).queryByTestId("note-file-remove-confirm")).toBeNull();
    expect(within(viewer).queryByRole("button", { name: /Remove/ })).toBeNull();
    expect(within(viewer).getByRole("button", { name: "Download" })).toBeEnabled();
  });

  it("names a note on the whole meeting as Your notes does, not by a time", async () => {
    const head: TimelineNote = { ...note("head", 0, file({ title: "agenda.png" })), kind: "head", anchor_ms: null };
    const tail: TimelineNote = {
      ...note("tail", 0, file({ id: 9, title: "actions.pdf", is_image: false })),
      kind: "tail",
      anchor_ms: null,
    };
    render(
      <NoteFilesProvider recordingId={RECORDING} notes={[head, tail]} noteEdits={noteEdits}>
        <CapturesGallery recordingId={RECORDING} timelineNotes={[head, tail]} segments={[]} noteEdits={noteEdits} />
      </NoteFilesProvider>,
    );

    const items = screen.getAllByTestId("capture-item");
    expect(items.map((item) => within(item).getAllByRole("button")[1].textContent)).toEqual([
      "Before the transcript",
      "After the transcript",
    ]);
    expect(screen.getByRole("button", { name: "Show in the transcript: the note after the transcript" })).toBeInTheDocument();
    expect(screen.queryByText("Meeting")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Open agenda.png, on the note before the transcript" }));
    const viewer = await screen.findByRole("dialog");
    expect(within(viewer).getByRole("img")).toHaveAttribute("alt", "agenda.png, on the note before the transcript");
    expect(viewer).toHaveTextContent("Note before the transcript: Note head");
  });

  it("keeps Retry and Discard for a failed upload after Stop", async () => {
    const outbox = noteOutboxFor(RECORDING);
    server.uploadFailures.push(NO_ANSWER);
    outbox.submit(
      { kind: "point", body: "Screen capture", anchorMs: 65_000 },
      { file: new File([new Uint8Array(8)], "screen-capture.png", { type: "image/png" }) },
    );
    render(<RecordingUnsavedNotes recordingId={RECORDING} readEndMs={() => 0} listUploads />);

    const row = await screen.findByTestId("unsaved-note-file");
    await vi.waitFor(() => expect(row).toHaveAttribute("data-upload-status", "failed"));
    expect(row).toHaveTextContent("File for the note at 01:05");
    fireEvent.click(within(row).getByRole("button", { name: "Discard screen-capture.png" }));

    expect(screen.queryByTestId("unsaved-note-file")).toBeNull();
    expect(outbox.hasUnsaved()).toBe(false);
  });

  it.each([
    { state: "loading", notes: null },
    { state: "empty", notes: [] },
  ])("keeps the gallery pane while its notes are $state", ({ notes }) => {
    render(
      <CapturesGallery
        recordingId={RECORDING}
        timelineNotes={notes}
        segments={[]}
        noteEdits={noteEdits}
      />,
    );
    const gallery = screen.getByTestId("captures-gallery");
    expect(gallery).toHaveAttribute("data-ui", "surface");
    expect(gallery).toHaveAttribute("data-ui-surface", "pane");
    expect(gallery).toHaveTextContent(notes === null ? "Loading captures…" : "No captures yet.");
  });

  it("shows its picture on the note's line, and nothing outside a recording page", () => {
    const { rerender } = render(<NoteFile noteId="n1" attachment={file({ use_in_notes: true })} />);
    expect(screen.queryByTestId("note-file")).toBeNull();

    rerender(
      <NoteFilesProvider recordingId={RECORDING} notes={[]} noteEdits={noteEdits}>
        <NoteFile noteId="n1" attachment={file({ use_in_notes: true })} />
      </NoteFilesProvider>,
    );

    const shown = screen.getByTestId("note-file");
    expect(shown.querySelector("img")?.getAttribute("src")).toContain("/documents/7/preview");
    expect(shown).toHaveTextContent("In notes");
  });

  it("shows a note as moved or edited on this page, and plays from where it is now", async () => {
    const onPlay = vi.fn();
    const listed = note("moved", 65_000, file());
    // The page's overlay: the note was moved to 01:30 and recaptioned here.
    const edits = {
      apply: <N,>(notes: readonly N[]) =>
        notes.map((n) => ({ ...n, anchor_ms: 90_000, body: "Budget slide" })),
    } as unknown as NoteEdits;
    const Opener = () => {
      const open = useOpenNoteFile();
      return <button onClick={() => open?.("moved")}>Open</button>;
    };
    render(
      <NoteFilesProvider recordingId={RECORDING} notes={[listed]} noteEdits={edits} onPlay={onPlay}>
        <Opener />
      </NoteFilesProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Open" }));
    const viewer = await screen.findByRole("dialog");
    expect(viewer).toHaveTextContent("Note at 01:30: Budget slide");
    fireEvent.click(within(viewer).getByRole("button", { name: "Play from 01:30" }));

    expect(onPlay).toHaveBeenCalledWith(90);
  });

  it("removes playback from an already-open file viewer when processing starts", async () => {
    const shown = note("still", 65_000, file());
    const onPlay = vi.fn();
    const Opener = () => {
      const open = useOpenNoteFile();
      return <button onClick={() => open?.(shown.id)}>Open</button>;
    };
    const page = (canPlayback: boolean) => (
      <NoteFilesProvider recordingId={RECORDING} notes={[shown]} noteEdits={noteEdits}
        onPlay={canPlayback ? onPlay : undefined}>
        <Opener />
      </NoteFilesProvider>
    );
    const view = render(page(true));
    fireEvent.click(screen.getByRole("button", { name: "Open" }));
    expect(within(await screen.findByRole("dialog")).getByRole("button", { name: "Play from 01:05" })).toBeEnabled();

    view.rerender(page(false));

    const viewer = screen.getByRole("dialog");
    expect(within(viewer).queryByRole("button", { name: "Play from 01:05" })).not.toBeInTheDocument();
    expect(within(viewer).getByRole("button", { name: "Download" })).toBeEnabled();
    expect(onPlay).not.toHaveBeenCalled();
  });

  it("keeps a file Nojoin can't read to download, its switch off with the reason", async () => {
    const Opener = () => {
      const open = useOpenNoteFile();
      return <button onClick={() => open?.("zip")}>Open</button>;
    };
    const archive = file({ title: "slides.zip", readable: false, is_image: false });
    render(
      <NoteFilesProvider recordingId={RECORDING} notes={[note("zip", 5_000, archive)]} noteEdits={noteEdits}>
        <Opener />
      </NoteFilesProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Open" }));
    const viewer = await screen.findByRole("dialog");

    expect(within(viewer).getByRole("switch")).toBeDisabled();
    expect(viewer).toHaveTextContent("Nojoin can't read this kind of file");
    expect(viewer.querySelector("img")).toBeNull();
    const preview = within(viewer).getByText("slides.zip", { selector: "span" }).parentElement;
    expect(preview?.tagName).toBe("P");
    expect(preview).toHaveAttribute("data-ui", "surface");
    expect(preview).toHaveAttribute("data-ui-surface", "inset");
    expect(within(viewer).getByRole("button", { name: "Download" })).toBeEnabled();
  });

  it("removes a captioned note's file after asking, and keeps the note", async () => {
    const onChanged = vi.fn();
    const captioned = { ...note("slide", 65_000, file()), body: "Budget slide" };
    removeNoteFile.mockResolvedValue({ note: { ...captioned, attachment: null } });
    const listAgain = vi.fn();
    noteOutboxFor(RECORDING).subscribeWrites(listAgain);
    const viewer = await openViewer(captioned, { onChanged });

    fireEvent.click(within(viewer).getByRole("button", { name: "Remove" }));

    const question = within(viewer).getByRole("group", {
      name: "Remove this file? Its note at 01:05 stays, with its text. Meeting notes that show this image are marked to regenerate. This cannot be undone.",
    });
    expect(within(question).getByRole("button", { name: "Cancel" })).toHaveFocus();
    expect(removeNoteFile).not.toHaveBeenCalled();
    fireEvent.click(within(question).getByRole("button", { name: "Remove file" }));

    await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(removeNoteFile).toHaveBeenCalledTimes(1);
    expect(removeNoteFile).toHaveBeenCalledWith(RECORDING, "slide");
    // The page reads the recording again, and a page that doesn't poll fetches
    // the list, so the note's line loses its file without a reload.
    expect(onChanged).toHaveBeenCalled();
    expect(listAgain).toHaveBeenCalled();
    expect(lastNotice()).toBe("File removed. Its note stays.");
  });

  describe("focus once the viewer closes", () => {
    const captioned = { ...note("slide", 65_000, file()), body: "Budget slide" };
    const Page = ({ shown }: { shown: TimelineNote }) => (
      <NoteFilesProvider recordingId={RECORDING} notes={[shown]} noteEdits={noteEdits}>
        <div tabIndex={-1} data-testid="section">
          <NoteFile noteId={shown.id} attachment={shown.attachment} />
        </div>
      </NoteFilesProvider>
    );
    const openFromItsButton = async () => {
      const opener = screen.getByRole("button", { name: "Open screen-capture.png" });
      opener.focus();
      fireEvent.click(opener);
      return { opener, viewer: await screen.findByRole("dialog") };
    };

    it.each([
      ["before the viewer has gone", true],
      ["after the viewer has gone", false],
    ])("goes to the file's section when Remove takes its button away, the list back %s", async (_when, early) => {
      removeNoteFile.mockResolvedValue({ note: { ...captioned, attachment: null } });
      const { rerender } = render(<Page shown={captioned} />);
      const { viewer } = await openFromItsButton();
      // The page's list comes back without the file, and its button goes.
      const listed = () => rerender(<Page shown={{ ...captioned, attachment: null }} />);

      fireEvent.click(within(viewer).getByRole("button", { name: "Remove" }));
      fireEvent.click(within(viewer).getByRole("button", { name: "Remove file" }));
      await vi.waitFor(() => expect(lastNotice()).toBe("File removed. Its note stays."));
      if (early) listed();
      await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      if (!early) listed();

      expect(screen.queryByTestId("note-file")).toBeNull();
      await vi.waitFor(() => expect(screen.getByTestId("section")).toHaveFocus());
    });

    it("goes back to the file's button on Close", async () => {
      render(<Page shown={captioned} />);
      const { opener, viewer } = await openFromItsButton();

      fireEvent.click(within(viewer).getByRole("button", { name: "Close" }));

      await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      await vi.waitFor(() => expect(opener).toHaveFocus());
    });
  });

  it("says a capture nobody captioned goes with its file, and Cancel keeps both", async () => {
    const capture = {
      ...note("still", 65_000, file({ use_in_notes: true, status: "READY" })),
      body: "Screen capture",
    };
    const viewer = await openViewer(capture);

    fireEvent.click(within(viewer).getByRole("button", { name: "Remove" }));
    const question = within(viewer).getByTestId("note-file-remove-confirm");
    expect(question).toHaveTextContent(
      "Remove this file and its note? The note at 01:05 has only the automatic text “Screen capture”, so it goes too. The file is used in notes, so notes already written are marked to regenerate. This cannot be undone.",
    );
    fireEvent.click(within(question).getByRole("button", { name: "Cancel" }));

    expect(within(viewer).queryByTestId("note-file-remove-confirm")).toBeNull();
    expect(within(viewer).getByRole("button", { name: "Remove" })).toHaveFocus();
    expect(removeNoteFile).not.toHaveBeenCalled();

    fireEvent.click(within(viewer).getByRole("button", { name: "Remove" }));
    fireEvent.click(within(viewer).getByRole("button", { name: "Remove file and note" }));

    await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(lastNotice()).toBe("File and note removed.");
  });

  it("says a note whose text is still its file's name goes with it", async () => {
    const named = { ...note("named", 65_000, file()), body: "screen-capture.png" };
    const viewer = await openViewer(named);

    fireEvent.click(within(viewer).getByRole("button", { name: "Remove" }));

    expect(
      within(viewer).getByRole("group", {
        name: "Remove this file and its note? The note at 01:05 has only the file's name as its text, so it goes too. Meeting notes that show this image are marked to regenerate. This cannot be undone.",
      }),
    ).toBeInTheDocument();
    fireEvent.click(within(viewer).getByRole("button", { name: "Remove file and note" }));

    await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(lastNotice()).toBe("File and note removed.");
  });

  it.each([
    ["Q3 Budget.XLSX", "head", "Remove this file and its note? The note before the transcript has only the file's name as its text, so it goes too."],
    ["q3 budget.xlsx", "head", "Remove this file? Its note before the transcript stays, with its text."],
    ["Q3 Budget", "head", "Remove this file? Its note before the transcript stays, with its text."],
    ["Q3 Budget.XLSX, for Friday", "head", "Remove this file? Its note before the transcript stays, with its text."],
    ["Screen capture", "head", "Remove this file? Its note before the transcript stays, with its text."],
  ] as const)("asks about a note reading %j by the exact file name", (body, kind, question) => {
    expect(removalQuestion({ kind, body }, { title: "Q3 Budget.XLSX", use_in_notes: false, is_image: false }, null)).toBe(
      `${question} This cannot be undone.`,
    );
  });

  it("says which notes already written go out of date: those that show the image or used the file", () => {
    const ask = (is_image: boolean, use_in_notes: boolean) =>
      removalQuestion({ kind: "point", body: "Budget" }, { title: "budget", is_image, use_in_notes }, 0);

    // Older notes, and ones the image was taken out of, do not show it.
    expect(ask(true, false)).toContain("Meeting notes that show this image are marked");
    for (const image of [true, false]) {
      expect(ask(image, true)).toContain("The file is used in notes, so notes already written");
    }
    expect(ask(false, false)).not.toContain("marked to regenerate");
  });

  it("counts a file already gone as removed, and keeps the viewer on any other failure", async () => {
    removeNoteFile.mockRejectedValueOnce(NO_ANSWER).mockRejectedValueOnce(coded(410, "note_deleted_elsewhere"));
    const onChanged = vi.fn();
    const viewer = await openViewer(note("gone", 65_000, file()), { onChanged });

    fireEvent.click(within(viewer).getByRole("button", { name: "Remove" }));
    fireEvent.click(within(viewer).getByRole("button", { name: "Remove file" }));
    await vi.waitFor(() => expect(lastNotice()).toBe("The file could not be removed."));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(onChanged).not.toHaveBeenCalled();

    fireEvent.click(within(viewer).getByRole("button", { name: "Remove file" }));

    await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(lastNotice()).toBe("This file was already removed.");
    expect(onChanged).toHaveBeenCalled();
  });

  it("leaves another file's viewer open when a removal closed with X finishes", async () => {
    let finish: (removal: NoteFileRemoval) => void = () => undefined;
    removeNoteFile.mockImplementationOnce(
      () => new Promise((resolve) => {
        finish = resolve;
      }),
    );
    const first = { ...note("first", 65_000, file()), body: "First slide" };
    const second = { ...note("second", 70_000, file({ id: 8, title: "second.png" })), body: "Second slide" };
    const Openers = () => {
      const open = useOpenNoteFile();
      return (
        <>
          <button onClick={() => open?.("first")}>Open first</button>
          <button onClick={() => open?.("second")}>Open second</button>
        </>
      );
    };
    render(
      <NoteFilesProvider recordingId={RECORDING} notes={[first, second]} noteEdits={noteEdits}>
        <Openers />
      </NoteFilesProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Open first" }));
    const viewer = await screen.findByRole("dialog");
    fireEvent.click(within(viewer).getByRole("button", { name: "Remove" }));
    fireEvent.click(within(viewer).getByRole("button", { name: "Remove file" }));

    fireEvent.click(within(viewer).getByRole("button", { name: "Close" }));
    await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "Open second" }));
    expect(await screen.findByRole("dialog", { name: "second.png" })).toBeInTheDocument();
    finish({ note: { ...first, attachment: null } });

    await vi.waitFor(() => expect(lastNotice()).toBe("File removed. Its note stays."));
    expect(screen.getByRole("dialog", { name: "second.png" })).toBeInTheDocument();
  });

  it("forgets the file's upload held for its note, so Retry can't bring it back", async () => {
    const outbox = noteOutboxFor(RECORDING);
    server.uploadFailures.push(NO_ANSWER);
    outbox.submit(
      { kind: "point", body: "Budget slide", anchorMs: 65_000 },
      { file: new File([new Uint8Array(8)], "screen-capture.png", { type: "image/png" }) },
    );
    const [entry] = outbox.getSnapshot().entries;
    await vi.waitFor(() =>
      expect(outbox.getSnapshot().uploads.get(entry.id)?.status).toBe("failed"),
    );
    // Its answer was lost, but the file landed: the list shows it on its note.
    const landed = { ...note(entry.id, 65_000, file()), body: "Budget slide" };
    removeNoteFile.mockResolvedValue({ note: { ...landed, attachment: null } });
    const viewer = await openViewer(landed);

    fireEvent.click(within(viewer).getByRole("button", { name: "Remove" }));
    fireEvent.click(within(viewer).getByRole("button", { name: "Remove file" }));

    await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(outbox.getSnapshot().uploads.size).toBe(0);
    expect(outbox.hasUnsaved()).toBe(false);
  });
});
