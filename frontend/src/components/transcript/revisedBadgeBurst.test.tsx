import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import TranscriptView from "@/components/TranscriptView";
import type { TranscriptSegment } from "@/types";
import { viewProps } from "./transcriptTestFixtures";

vi.mock("@/lib/notificationStore", () => ({
  useNotificationStore: () => ({ addNotification: vi.fn() }),
}));

const NOW = Date.parse("2026-10-30T09:00:00Z");

// Lines stamped a millisecond apart, as one bulk write of a long transcript
// stamps them (a find and replace across it, a speaker merge).
const burst = (count: number, firstStamp: number, wording = "of the meeting"): TranscriptSegment[] =>
  Array.from({ length: count }, (_, index) => ({
    id: `line-${index}`,
    revision: 1,
    speaker: index % 2 ? "B" : "A",
    start: index * 2,
    end: index * 2 + 1.5,
    text: `Line ${index} ${wording}.`,
    updated_at: new Date(firstStamp + index).toISOString(),
  }));

// "Revised" marks a change made after the view first showed the lines, so the
// view first shows them as an hour-old write left them.
const renderBurst = (count: number, firstStamp: number) => {
  const view = render(<TranscriptView {...viewProps(burst(count, NOW - 3_600_000, "as first written"))} />);
  view.rerender(<TranscriptView {...viewProps(burst(count, firstStamp))} />);
  return view;
};

describe("Revised badges after a bulk write", () => {
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("clears the rest of a burst a second after its first badge, not one line at a time", () => {
    vi.useFakeTimers({ toFake: ["Date", "setTimeout", "clearTimeout"] });
    vi.setSystemTime(NOW);
    // Stamped over 300 ms, the first line's badge 1 s from expiry.
    renderBurst(300, NOW - 14_000);
    expect(screen.getAllByText("Revised")).toHaveLength(300);
    expect(vi.getTimerCount()).toBe(1);

    act(() => vi.advanceTimersToNextTimer());
    expect(Date.now()).toBe(NOW + 1_000);
    expect(screen.getAllByText("Revised")).toHaveLength(299);

    act(() => vi.advanceTimersToNextTimer());
    expect(Date.now()).toBe(NOW + 2_000);
    expect(screen.queryByText("Revised")).not.toBeInTheDocument();
    expect(vi.getTimerCount()).toBe(0);
  });
});
