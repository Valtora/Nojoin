import { create } from "zustand";

import { dismissUpdateNotice, getUpdateNotice } from "@/lib/api";
import type { UpdateNotice, UpdateNoticeAction } from "@/types";

/** Where the release notes and the upgrade commands are. */
export const UPDATES_HREF = "/settings/updates";
/** How often a tab that stays on screen asks again. */
export const UPDATE_RECHECK_MS = 60 * 60 * 1000;
/** A tab coming back on screen asks again once its last check is this old. */
export const UPDATE_STALE_MS = 15 * 60 * 1000;

interface UpdateNoticeState {
  /** The server's last answer, or null before the first. */
  notice: UpdateNotice | null;
  /** Asks now. A check that fails leaves the last answer standing. */
  check: () => Promise<void>;
  /** Hides the notification and tells the server. Rejects if it was not saved. */
  dismiss: (action: UpdateNoticeAction, version: string) => Promise<void>;
  /** Both forget the last answer, which was one account's and not the next's. */
  startChecking: () => void;
  stopChecking: () => void;
}

const isHidden = () => document.visibilityState === "hidden";

/**
 * Whether this server is behind the latest release, as the server last said.
 *
 * One answer feeds both the notification (`UpdateNotice`) and the entry in the
 * navigation (`UpdateNavItem`), so they cannot disagree. The server decides
 * what to show and remembers what was put off, so a release published, an
 * upgrade finished or a choice made in another tab all arrive with the next
 * check. Nothing is asked while the tab is hidden.
 */
export const useUpdateNoticeStore = create<UpdateNoticeState>((set, get) => {
  let running = false;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let lastCheckedAt: number | null = null;
  let inFlight: Promise<void> | null = null;
  // Moves on as a dismissal is sent and again once it is saved. An answer asked
  // for before either may not know of it yet.
  let dismissals = 0;
  // Moves on with each start and stop. The sign-in page is reached without a
  // reload, so a request can outlive the account that sent it.
  let session = 0;

  const clearTimer = () => {
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
  };

  const scheduleNext = () => {
    clearTimer();
    if (!running || isHidden()) return;
    const due = (lastCheckedAt ?? 0) + UPDATE_RECHECK_MS - Date.now();
    timer = setTimeout(() => void get().check(), Math.max(due, 0));
  };

  const onVisibilityChange = () => {
    if (isHidden()) {
      clearTimer();
    } else if (lastCheckedAt === null || Date.now() - lastCheckedAt >= UPDATE_STALE_MS) {
      void get().check();
    } else {
      scheduleNext();
    }
  };

  const runCheck = async () => {
    clearTimer();
    const askedIn = session;
    const askedAfter = dismissals;
    const answer = await getUpdateNotice().catch(() => null);
    if (askedIn !== session) return;
    inFlight = null;
    lastCheckedAt = Date.now();
    if (answer) {
      const current = askedAfter === dismissals;
      set({ notice: current ? answer : { ...answer, show_toast: false } });
    }
    scheduleNext();
  };

  /** Starts clean, with nothing asked or answered for whoever came before. */
  const forget = () => {
    session += 1;
    clearTimer();
    inFlight = null;
    lastCheckedAt = null;
    set({ notice: null });
  };

  return {
    notice: null,

    check: () => {
      inFlight ??= runCheck();
      return inFlight;
    },

    dismiss: async (action, version) => {
      dismissals += 1;
      const { notice } = get();
      if (notice) set({ notice: { ...notice, show_toast: false } });
      try {
        await dismissUpdateNotice(action, version);
      } finally {
        dismissals += 1;
      }
    },

    startChecking: () => {
      if (running) return;
      running = true;
      forget();
      document.addEventListener("visibilitychange", onVisibilityChange);
      onVisibilityChange();
    },

    stopChecking: () => {
      running = false;
      document.removeEventListener("visibilitychange", onVisibilityChange);
      forget();
    },
  };
});
