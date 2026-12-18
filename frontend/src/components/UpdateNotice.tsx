"use client";

import { useRouter } from "next/navigation";
import { useEffect } from "react";

import { useCapture } from "@/lib/capture/CaptureProvider";
import { useNotificationStore } from "@/lib/notificationStore";
import { useServiceStatusStore } from "@/lib/serviceStatusStore";
import { UPDATES_HREF, useUpdateNoticeStore } from "@/lib/updateNoticeStore";
import type { UpdateNoticeAction } from "@/types";

/**
 * Tells an owner or admin, with a notification, that a newer release is out.
 *
 * It also keeps the shared answer in `updateNoticeStore` fresh, which the
 * entry in the navigation reads. The server decides whether to show it:
 *   See what's new -> opens Settings > Updates, and counts as Later
 *   Later / x      -> hidden for the rest of this login, for this release
 *   Snooze         -> hidden for a week; not offered for a security release
 *
 * It follows the answer: a newer release replaces it, and it goes once the
 * server is updated or another tab puts it off.
 */
export default function UpdateNotice() {
  const router = useRouter();
  const { ownedRecordingId, status } = useCapture();
  const notice = useUpdateNoticeStore((state) => state.notice);
  const check = useUpdateNoticeStore((state) => state.check);
  const dismiss = useUpdateNoticeStore((state) => state.dismiss);
  const startChecking = useUpdateNoticeStore((state) => state.startChecking);
  const stopChecking = useUpdateNoticeStore((state) => state.stopChecking);
  const serverVersion = useServiceStatusStore((state) => state.backendVersion);
  const addNotification = useNotificationStore((state) => state.addNotification);
  const dismissToast = useNotificationStore((state) => state.dismissToast);

  const installed = notice?.current_version ?? null;
  const latest = notice?.latest_version ?? null;
  const isSecurity = notice?.is_security_update ?? false;
  // Nothing covers a capture this tab runs, from the share picker to the end
  // of its upload; the navigation entry shows meanwhile. A paused capture this
  // tab no longer holds, after a reload, does not count: it can wait for ever.
  const capturing =
    ownedRecordingId !== null || status === "starting" || status === "finalizing";
  const show = Boolean(notice?.show_toast) && !capturing;

  useEffect(() => {
    startChecking();
    return stopChecking;
  }, [startChecking, stopChecking]);

  // The health poll sees an upgraded server come back long before the next
  // check is due.
  useEffect(() => {
    if (serverVersion && installed && serverVersion !== installed) {
      void check();
    }
  }, [serverVersion, installed, check]);

  useEffect(() => {
    if (!show || !latest || !installed) return;

    const choose = (action: UpdateNoticeAction) => {
      void dismiss(action, latest).catch(() => {
        addNotification({
          type: "error",
          message: "Could not save that choice, so the update notification will return.",
        });
      });
    };

    const id = addNotification({
      id: `update-available-${latest}`,
      type: isSecurity ? "warning" : "info",
      persistent: true,
      message: isSecurity
        ? `Nojoin ${latest} is a security update for this server, which is running ${installed}. Update as soon as you can.`
        : `Nojoin ${latest} is available. This server is running ${installed}.`,
      actions: [
        {
          label: "See what's new",
          variant: "primary",
          leavesPage: true,
          onClick: () => {
            choose("later");
            router.push(UPDATES_HREF);
          },
        },
        { label: "Later", onClick: () => choose("later") },
        ...(isSecurity
          ? []
          : [{ label: "Snooze for a week", onClick: () => choose("snooze") }]),
      ],
      onClose: () => choose("later"),
    });
    return () => dismissToast(id);
  }, [show, latest, installed, isSecurity, dismiss, addNotification, dismissToast, router]);

  return null;
}
