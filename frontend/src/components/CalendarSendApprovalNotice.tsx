"use client";

import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef } from "react";

import { getCalendarSendApprovals } from "@/lib/api";
import {
  SEND_APPROVALS_CARD_ID,
  SEND_APPROVALS_HREF,
  SEND_APPROVALS_PATH,
  describeSendApproval,
  sendApprovalToastId,
} from "@/lib/calendarSendApprovals";
import { useNotificationStore } from "@/lib/notificationStore";
import { useServiceStatusStore } from "@/lib/serviceStatusStore";

const CLOSED_KEY = "nojoin-closed-send-approvals";

function closedIds(): Set<number> {
  try {
    const raw = window.sessionStorage.getItem(CLOSED_KEY);
    const parsed: unknown = raw ? JSON.parse(raw) : [];
    return new Set(Array.isArray(parsed) ? parsed.filter((id): id is number => typeof id === "number") : []);
  } catch {
    return new Set();
  }
}

function rememberClosed(id: number): void {
  try {
    const ids = closedIds();
    ids.add(id);
    window.sessionStorage.setItem(CLOSED_KEY, JSON.stringify(Array.from(ids).slice(-50)));
  } catch {
    // Without storage a closed notification comes back on the next page load.
  }
}

/**
 * Raises a persistent notification for each calendar send an assistant asked
 * for that waits for the user's approval, with **Review** to open the list.
 *
 * It rides the health poll, which names the user's waiting requests, rather
 * than polling for them itself. A request that stops waiting, because it was
 * decided here or elsewhere or it expired, takes its notification with it.
 * Closing one keeps it closed for the rest of this tab's session.
 */
export default function CalendarSendApprovalNotice() {
  const pendingIds = useServiceStatusStore((state) => state.pendingSendApprovalIds);
  const addNotification = useNotificationStore((state) => state.addNotification);
  const dismissToast = useNotificationStore((state) => state.dismissToast);
  const router = useRouter();
  const shownRef = useRef<Set<number>>(new Set());

  const review = useCallback(() => {
    if (window.location.pathname === SEND_APPROVALS_PATH) {
      document
        .getElementById(SEND_APPROVALS_CARD_ID)
        ?.scrollIntoView({ block: "start", behavior: "smooth" });
      return;
    }
    router.push(SEND_APPROVALS_HREF);
  }, [router]);

  useEffect(() => {
    const waiting = new Set(pendingIds);
    for (const id of Array.from(shownRef.current)) {
      if (!waiting.has(id)) {
        dismissToast(sendApprovalToastId(id));
        shownRef.current.delete(id);
      }
    }
    const closed = closedIds();
    const fresh = pendingIds.filter((id) => !shownRef.current.has(id) && !closed.has(id));
    if (fresh.length === 0) {
      return;
    }
    let cancelled = false;
    void getCalendarSendApprovals({ limit: 50 })
      .then((page) => {
        if (cancelled) {
          return;
        }
        for (const approval of page.items) {
          if (!fresh.includes(approval.id) || approval.status !== "pending_approval") {
            continue;
          }
          shownRef.current.add(approval.id);
          addNotification({
            id: sendApprovalToastId(approval.id),
            type: "info",
            persistent: true,
            message: describeSendApproval(approval),
            actions: [{ label: "Review", variant: "primary", leavesPage: true, onClick: review }],
            onClose: () => rememberClosed(approval.id),
          });
        }
      })
      .catch(() => {
        // The list holds the request either way; the next poll tries again.
      });
    return () => {
      cancelled = true;
    };
  }, [pendingIds, addNotification, dismissToast, review]);

  return null;
}
