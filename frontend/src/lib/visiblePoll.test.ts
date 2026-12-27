import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { setTabHidden } from "@/test/tabVisibility";
import { pollWhileVisible } from "./visiblePoll";

describe("pollWhileVisible", () => {
  beforeEach(() => { vi.useFakeTimers(); });
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("asks nothing while hidden, then once on return, and carries on from there", async () => {
    const poll = vi.fn();
    const stop = pollWhileVisible(poll, 1000);
    vi.advanceTimersByTime(1000);
    expect(poll).toHaveBeenCalledTimes(1);

    await setTabHidden(true);
    vi.advanceTimersByTime(60_400);
    expect(poll).toHaveBeenCalledTimes(1);
    await setTabHidden(false);
    expect(poll).toHaveBeenCalledTimes(2);
    vi.advanceTimersByTime(999);
    expect(poll).toHaveBeenCalledTimes(2);
    vi.advanceTimersByTime(1);
    expect(poll).toHaveBeenCalledTimes(3);

    // Nothing fell due in a short absence.
    await setTabHidden(true);
    vi.advanceTimersByTime(500);
    await setTabHidden(false);
    expect(poll).toHaveBeenCalledTimes(3);

    stop();
    vi.advanceTimersByTime(5000);
    await setTabHidden(true);
    await setTabHidden(false);
    expect(poll).toHaveBeenCalledTimes(3);
  });

  it("carries on while hidden for as long as something needs it", async () => {
    let needed = true;
    const poll = vi.fn();
    const stop = pollWhileVisible(poll, 1000, () => needed);
    await setTabHidden(true);
    vi.advanceTimersByTime(3000);
    expect(poll).toHaveBeenCalledTimes(3);
    needed = false;
    vi.advanceTimersByTime(3000);
    expect(poll).toHaveBeenCalledTimes(3);
    stop();
  });
});
