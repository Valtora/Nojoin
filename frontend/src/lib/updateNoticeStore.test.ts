import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { UpdateNotice } from "@/types";

import {
  UPDATE_RECHECK_MS,
  UPDATE_STALE_MS,
  useUpdateNoticeStore,
} from "./updateNoticeStore";

const getUpdateNotice = vi.fn();
const dismissUpdateNotice = vi.fn();

vi.mock("@/lib/api", () => ({
  getUpdateNotice: (...args: unknown[]) => getUpdateNotice(...args),
  dismissUpdateNotice: (...args: unknown[]) => dismissUpdateNotice(...args),
}));

const answer = (overrides: Partial<UpdateNotice> = {}): UpdateNotice => ({
  is_update_available: true,
  show_toast: true,
  is_security_update: false,
  current_version: "9.1.0",
  latest_version: "9.2.0",
  ...overrides,
});

const store = () => useUpdateNoticeStore.getState();
let visibility: DocumentVisibilityState = "visible";
const turn = (next: DocumentVisibilityState) => {
  visibility = next;
  document.dispatchEvent(new Event("visibilitychange"));
};
/** Lets time pass and whatever it set off settle. */
const pass = (ms: number) => vi.advanceTimersByTimeAsync(ms);

describe("updateNoticeStore", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    visibility = "visible";
    vi.spyOn(document, "visibilityState", "get").mockImplementation(() => visibility);
    getUpdateNotice.mockReset().mockResolvedValue(answer());
    dismissUpdateNotice.mockReset().mockResolvedValue(undefined);
    useUpdateNoticeStore.setState({ notice: null });
  });

  afterEach(() => {
    store().stopChecking();
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it("asks at the start and then hourly while the tab is on screen", async () => {
    store().startChecking();
    await pass(0);
    expect(getUpdateNotice).toHaveBeenCalledTimes(1);
    expect(store().notice).toEqual(answer());

    await pass(UPDATE_RECHECK_MS - 1);
    expect(getUpdateNotice).toHaveBeenCalledTimes(1);

    getUpdateNotice.mockResolvedValue(answer({ latest_version: "9.3.0" }));
    await pass(1);
    expect(getUpdateNotice).toHaveBeenCalledTimes(2);
    expect(store().notice?.latest_version).toBe("9.3.0");

    await pass(UPDATE_RECHECK_MS);
    expect(getUpdateNotice).toHaveBeenCalledTimes(3);
  });

  it("asks nothing while hidden, and again on return once the last check is old", async () => {
    store().startChecking();
    await pass(0);
    turn("hidden");
    await pass(UPDATE_RECHECK_MS * 5);
    expect(getUpdateNotice).toHaveBeenCalledTimes(1);

    turn("visible");
    await pass(0);
    expect(getUpdateNotice).toHaveBeenCalledTimes(2);
  });

  it("keeps to the hour when the tab comes back sooner than that", async () => {
    store().startChecking();
    await pass(0);
    await pass(UPDATE_STALE_MS - 60_000);
    turn("hidden");
    await pass(59_999);
    turn("visible");
    await pass(0);
    expect(getUpdateNotice).toHaveBeenCalledTimes(1);

    // An hour after the last check, not after the return.
    await pass(UPDATE_RECHECK_MS - UPDATE_STALE_MS);
    expect(getUpdateNotice).toHaveBeenCalledTimes(1);
    await pass(1);
    expect(getUpdateNotice).toHaveBeenCalledTimes(2);
  });

  it("waits for a tab opened in the background to be looked at", async () => {
    visibility = "hidden";
    store().startChecking();
    await pass(UPDATE_RECHECK_MS * 2);
    expect(getUpdateNotice).not.toHaveBeenCalled();

    turn("visible");
    await pass(0);
    expect(getUpdateNotice).toHaveBeenCalledTimes(1);
  });

  it("keeps the last answer when a check fails, and asks again an hour later", async () => {
    store().startChecking();
    await pass(0);
    const before = store().notice;

    getUpdateNotice.mockRejectedValue(new Error("offline"));
    await pass(UPDATE_RECHECK_MS);
    expect(getUpdateNotice).toHaveBeenCalledTimes(2);
    expect(store().notice).toBe(before);

    getUpdateNotice.mockResolvedValue(answer({ is_update_available: false, show_toast: false }));
    await pass(UPDATE_RECHECK_MS);
    expect(store().notice?.is_update_available).toBe(false);
  });

  it("stops with the page", async () => {
    store().startChecking();
    await pass(0);
    store().stopChecking();
    await pass(UPDATE_RECHECK_MS * 3);
    turn("hidden");
    turn("visible");
    await pass(0);
    expect(getUpdateNotice).toHaveBeenCalledTimes(1);
  });

  // The sign-in page is reached and left without a reload, so whoever signs in
  // next meets the same store.
  it("forgets one account's answer before the next signs in, whose check fails", async () => {
    store().startChecking();
    await pass(0);
    expect(store().notice).not.toBeNull();

    store().stopChecking();
    expect(store().notice).toBeNull();

    getUpdateNotice.mockRejectedValue(new Error("offline"));
    store().startChecking();
    await pass(0);
    expect(getUpdateNotice).toHaveBeenCalledTimes(2);
    expect(store().notice).toBeNull();
  });

  it("clears an answer that landed while nobody was signed in", async () => {
    await store().check();
    expect(store().notice).not.toBeNull();

    getUpdateNotice.mockRejectedValue(new Error("offline"));
    store().startChecking();
    expect(store().notice).toBeNull();
    await pass(0);
    expect(store().notice).toBeNull();
  });

  it("neither joins nor believes a request sent before the stop", async () => {
    const replies: Array<(value: UpdateNotice) => void> = [];
    getUpdateNotice.mockImplementation(
      () => new Promise<UpdateNotice>((resolve) => replies.push(resolve)),
    );
    const nothing = answer({ is_update_available: false, show_toast: false, latest_version: null });

    store().startChecking();
    store().stopChecking();
    store().startChecking();
    expect(getUpdateNotice).toHaveBeenCalledTimes(2);

    // The old one answers first: ignored, and the new one is still the one
    // another part of the page joins.
    replies[0](answer());
    await pass(0);
    expect(store().notice).toBeNull();
    void store().check();
    expect(getUpdateNotice).toHaveBeenCalledTimes(2);

    replies[1](nothing);
    await pass(0);
    expect(store().notice).toEqual(nothing);
  });

  it("ignores an old answer that comes after the new one", async () => {
    const replies: Array<(value: UpdateNotice) => void> = [];
    getUpdateNotice.mockImplementation(
      () => new Promise<UpdateNotice>((resolve) => replies.push(resolve)),
    );
    const nothing = answer({ is_update_available: false, show_toast: false, latest_version: null });

    store().startChecking();
    store().stopChecking();
    store().startChecking();
    replies[1](nothing);
    await pass(0);
    replies[0](answer());
    await pass(0);

    expect(store().notice).toEqual(nothing);
  });

  it("ends strict mode's double mount with one live check", async () => {
    store().startChecking();
    store().stopChecking();
    store().startChecking();
    await pass(0);
    expect(store().notice).toEqual(answer());

    getUpdateNotice.mockClear();
    await pass(UPDATE_RECHECK_MS - 1);
    expect(getUpdateNotice).not.toHaveBeenCalled();
    await pass(1);
    expect(getUpdateNotice).toHaveBeenCalledTimes(1);
    turn("hidden");
    await pass(UPDATE_STALE_MS);
    turn("visible");
    await pass(0);
    expect(getUpdateNotice).toHaveBeenCalledTimes(2);
  });

  it("sends one request when two parts of the page ask at once", async () => {
    await Promise.all([store().check(), store().check()]);
    expect(getUpdateNotice).toHaveBeenCalledTimes(1);
  });

  it("hides the notification at once on a dismissal and leaves the update itself", async () => {
    await store().check();
    const saved = store().dismiss("snooze", "9.2.0");
    expect(store().notice).toMatchObject({ show_toast: false, is_update_available: true });
    await saved;
    expect(dismissUpdateNotice).toHaveBeenCalledWith("snooze", "9.2.0");
  });

  it.each(["before the dismissal was sent", "before it was saved"])(
    "does not bring the notification back on an answer asked for %s",
    async (moment) => {
      store().startChecking();
      await pass(0);
      let reply: (value: UpdateNotice) => void = () => undefined;
      getUpdateNotice.mockImplementation(
        () => new Promise<UpdateNotice>((resolve) => (reply = resolve)),
      );
      let save: () => void = () => undefined;
      dismissUpdateNotice.mockImplementation(() => new Promise<void>((resolve) => (save = resolve)));

      let check: Promise<void>;
      let saved: Promise<void>;
      if (moment === "before it was saved") {
        saved = store().dismiss("later", "9.2.0");
        check = store().check();
      } else {
        check = store().check();
        saved = store().dismiss("later", "9.2.0");
      }
      save();
      await saved;
      reply(answer({ latest_version: "9.2.0" }));
      await check;
      expect(store().notice).toMatchObject({ show_toast: false, is_update_available: true });

      // The next one knows of it, and the hourly check carries on.
      getUpdateNotice.mockResolvedValue(answer({ latest_version: "9.3.0" }));
      await pass(UPDATE_RECHECK_MS);
      expect(store().notice).toMatchObject({ show_toast: true, latest_version: "9.3.0" });
    },
  );

  it("passes on that a choice was not saved", async () => {
    await store().check();
    dismissUpdateNotice.mockRejectedValue(new Error("offline"));
    await expect(store().dismiss("later", "9.2.0")).rejects.toThrow("offline");
    expect(store().notice?.show_toast).toBe(false);
  });
});
