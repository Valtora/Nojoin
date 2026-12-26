import { create } from "zustand";
import type { DeploymentWarning } from "@/types";
import { recordRequestOutcome } from "@/lib/connectivity/monitor";

interface DetailedHealthStatus {
  status: string;
  version: string;
  /** Admin-only, as is the next: absent for standard users, who cannot act on either. */
  deployment_warnings?: DeploymentWarning[];
  telemetry_notice_pending?: boolean;
  /** The caller's calendar sends waiting for approval, newest first. */
  calendar_send_approvals_pending?: number[];
  components: {
    db: string;
    worker: string;
  };
}

/**
 * Health *content* only: the subsystem status the backend reports about itself
 * (db, worker, version, deployment warnings). Backend *reachability* is a
 * separate concern owned by the connectivity monitor — a failure to load this
 * content must never assert "unreachable", it only means the content is stale.
 */
interface ServiceStatusState {
  db: boolean;
  worker: boolean;
  backendVersion: string | null;
  deploymentWarnings: DeploymentWarning[];
  /** True only for admins of an install that has not yet answered the notice. */
  telemetryNoticePending: boolean;
  /**
   * Ids of the user's calendar sends waiting for approval, newest first. The
   * array is replaced only when its contents change, so subscribers re-render
   * for a new or decided request and not for every poll.
   */
  pendingSendApprovalIds: number[];
  isPolling: boolean;
  refreshHealth: () => Promise<void>;
  startPolling: () => void;
  stopPolling: () => void;
}

const HEALTH_POLL_INTERVAL_MS = 15_000;
const HEALTH_REQUEST_TIMEOUT_MS = 8_000;

export const useServiceStatusStore = create<ServiceStatusState>((set, get) => {
  let healthTimer: ReturnType<typeof setTimeout> | null = null;

  const clearHealthTimer = () => {
    if (healthTimer) {
      clearTimeout(healthTimer);
      healthTimer = null;
    }
  };

  const scheduleNext = () => {
    if (!get().isPolling) {
      return;
    }
    clearHealthTimer();
    healthTimer = setTimeout(
      () => void get().refreshHealth(),
      HEALTH_POLL_INTERVAL_MS,
    );
  };

  return {
    db: true,
    worker: true,
    backendVersion: null,
    deploymentWarnings: [],
    telemetryNoticePending: false,
    pendingSendApprovalIds: [],
    isPolling: false,

    refreshHealth: async () => {
      // A hidden tab throttles timers and deprioritises fetches, so a probe can
      // falsely fail; stale content for a backgrounded tab is harmless. Skip
      // while hidden — the connectivity monitor owns reachability separately.
      if (
        typeof document !== "undefined" &&
        document.visibilityState === "hidden"
      ) {
        scheduleNext();
        return;
      }

      const apiBaseUrl = (process.env.NEXT_PUBLIC_API_URL || "/api").replace(
        /\/$/,
        "",
      );

      const controller = new AbortController();
      const timeoutId = setTimeout(
        () => controller.abort(),
        HEALTH_REQUEST_TIMEOUT_MS,
      );

      try {
        const response = await fetch(`${apiBaseUrl}/v1/system/health`, {
          signal: controller.signal,
          method: "GET",
          credentials: "include",
        });

        clearTimeout(timeoutId);

        // Any HTTP answer — even 401/500 — proves the backend is reachable,
        // independent of whether the payload was usable.
        recordRequestOutcome({ reachedServer: true });

        if (response.ok) {
          const data: DetailedHealthStatus = await response.json();
          // Absent when the server could not read them: keep the last known.
          const pending = data.calendar_send_approvals_pending;
          const current = get().pendingSendApprovalIds;
          const pendingChanged =
            Array.isArray(pending) &&
            (pending.length !== current.length ||
              pending.some((id, index) => id !== current[index]));
          set({
            db: data.components.db === "connected",
            worker: data.components.worker === "active",
            backendVersion: data.version,
            // Both absent for non-admins, who must never see them.
            deploymentWarnings: data.deployment_warnings ?? [],
            telemetryNoticePending: data.telemetry_notice_pending === true,
            ...(pendingChanged ? { pendingSendApprovalIds: pending } : {}),
          });
        }
      } catch {
        // A request that failed before its answer leaves the timer set.
        clearTimeout(timeoutId);
        // Transport failure: hand it to the connectivity monitor, which will
        // confirm with a dedicated probe. Keep the last-known content as-is.
        recordRequestOutcome({ reachedServer: false });
      }

      scheduleNext();
    },

    startPolling: () => {
      if (get().isPolling) {
        return;
      }

      set({ isPolling: true });
      void get().refreshHealth();
    },

    stopPolling: () => {
      set({ isPolling: false });
      clearHealthTimer();
    },
  };
});
