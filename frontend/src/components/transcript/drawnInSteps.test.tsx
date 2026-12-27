import { act, fireEvent, render, screen } from "@testing-library/react";
import type { ComponentProps } from "react";
import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { scrollTranscriptToNote } from "@/components/notes/transcriptJump";
import TranscriptView from "@/components/TranscriptView";
import type { TimelineNote, TranscriptSegment } from "@/types";

import { FIRST_GROUPS } from "./_hooks/useDrawnGroups";

// The work left for when the page is free, held here until a test lets it run.
const held: (() => void)[] = [];
vi.mock("react", async (original) => ({
  ...(await original<typeof import("react")>()),
  startTransition: (work: () => void) => held.push(work),
}));
vi.mock("@/lib/notificationStore", () => ({
  useNotificationStore: () => ({ addNotification: vi.fn() }),
}));

const LINES = 250;
const segments: TranscriptSegment[] = Array.from({ length: LINES }, (_, index) => ({
  id: `u${index}`, speaker: "S0", start: index * 10, end: index * 10 + 5, text: `Line ${index}.`,
}));
const note = (id: string, change: Partial<TimelineNote>) => ({
  id, recording_id: "rec-1", kind: "point", body: id, anchor_ms: 0, revision: 1,
  created_at: "2026-10-27T10:00:00Z", updated_at: "2026-10-27T10:00:00Z", ...change,
}) as TimelineNote;
const notes = [note("near the end", { anchor_ms: 2_401_000 }), note("closing", { kind: "tail" })];

type Props = ComponentProps<typeof TranscriptView>;
const props = (change: Partial<Props> = {}): Props => ({
  recordingId: "rec-1", segments, currentTime: -1, onPlaySegment: vi.fn(), isPlaying: false,
  onPause: vi.fn(), onResume: vi.fn(), speakerMap: {}, speakers: [], globalSpeakers: [],
  onRenameSpeaker: vi.fn(), onUpdateSegmentSpeaker: vi.fn(), onUpdateSegmentText: vi.fn(),
  onFindAndReplace: vi.fn(), speakerColors: {}, onUndo: vi.fn(), onRedo: vi.fn(), canUndo: false,
  canRedo: false, onExport: vi.fn(), timelineNotes: notes, ...change,
});

const drawnLines = () =>
  [...document.querySelectorAll<HTMLElement>("[data-order-index]")].map((row) => Number(row.dataset.orderIndex));
const drawTheRest = async () => {
  while (held.length) await act(async () => held.splice(0).forEach((work) => work()));
};

// jsdom has no layout: each line's text sits 100 px below the one before.
const originals = {
  offsetTop: Object.getOwnPropertyDescriptor(HTMLElement.prototype, "offsetTop")!,
  scrollTo: Element.prototype.scrollTo,
};
const scrolledTo = vi.fn();
beforeAll(() => {
  Object.defineProperty(HTMLElement.prototype, "offsetTop", {
    configurable: true,
    get() { return 100 * Number((this as HTMLElement).id.replace(/^segment-u/, "") || 0); },
  });
  Element.prototype.scrollTo = scrolledTo as unknown as Element["scrollTo"];
});
afterAll(() => {
  Object.defineProperty(HTMLElement.prototype, "offsetTop", originals.offsetTop);
  Element.prototype.scrollTo = originals.scrollTo;
});
beforeEach(() => {
  held.length = 0;
  scrolledTo.mockClear();
});

describe("a long transcript drawn in steps", () => {
  it("opens on its first lines, then draws the rest in order and its closing note last", async () => {
    render(<TranscriptView {...props()} />);
    expect(drawnLines()).toEqual(segments.slice(0, FIRST_GROUPS).map((_, index) => index));
    // Drawn now, it would read as following the last line drawn so far.
    expect(screen.queryByText("closing")).toBeNull();

    await drawTheRest();
    expect(drawnLines()).toEqual(segments.map((_, index) => index));
    const last = document.querySelector(`[data-order-index="${LINES - 1}"]`)!;
    expect(last.compareDocumentPosition(screen.getByText("closing"))).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
  });

  const far = { top: 100 * 240, behavior: "smooth" };
  it.each([
    ["a match in Find", far, () => {
      fireEvent.click(screen.getByRole("button", { name: "Search" }));
      fireEvent.change(screen.getByPlaceholderText("Find..."), { target: { value: "Line 240." } });
    }],
    ["playback, or Play from here in Analytics", far, (view: ReturnType<typeof render>) =>
      view.rerender(<TranscriptView {...props({ currentTime: 2401 })} />)],
    // Its own place on the page, which jsdom puts at the top.
    ["a note in Your notes", { top: 0, behavior: "smooth" }, () => scrollTranscriptToNote("near the end", 240)],
  ])("holds %s until its line is there", async (_, where, jump) => {
    const view = render(<TranscriptView {...props()} />);
    jump(view);
    expect(scrolledTo).not.toHaveBeenCalled();

    await drawTheRest();
    expect(scrolledTo).toHaveBeenCalledExactlyOnceWith(where);
  });

  it("goes only where the last of two held jumps asked", async () => {
    const view = render(<TranscriptView {...props()} />);
    view.rerender(<TranscriptView {...props({ currentTime: 1001 })} />);
    view.rerender(<TranscriptView {...props({ currentTime: 2001 })} />);
    await drawTheRest();
    expect(scrolledTo).toHaveBeenCalledExactlyOnceWith({ top: 100 * 200, behavior: "smooth" });
  });

  it("draws any later change in full", async () => {
    const view = render(<TranscriptView {...props()} />);
    await drawTheRest();
    const longer = [...segments, ...segments.map((segment, index) => ({
      ...segment, id: `u${LINES + index}`, start: segment.start + LINES * 10, end: segment.end + LINES * 10,
    }))];
    view.rerender(<TranscriptView {...props({ segments: longer })} />);
    expect(drawnLines()).toHaveLength(2 * LINES);
  });

  it("draws every line of the live view, and keeps them once the meeting is processed", () => {
    const live = { hasLoaded: true, capturing: true } as Props["live"];
    const view = render(<TranscriptView {...props({ live })} />);
    expect(drawnLines()).toHaveLength(LINES);
    view.rerender(<TranscriptView {...props()} />);
    expect(drawnLines()).toHaveLength(LINES);
  });
});
