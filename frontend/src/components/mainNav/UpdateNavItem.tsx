"use client";

import { CircleArrowUp, ShieldAlert } from "lucide-react";
import { useRouter } from "next/navigation";

import { useNavigationStore } from "@/lib/store";
import { UPDATES_HREF, useUpdateNoticeStore } from "@/lib/updateNoticeStore";

import NavItem from "./NavItem";

/**
 * The navigation entry an owner or admin sees for as long as this server is
 * behind the latest release. Nothing dismisses it but updating.
 */
export default function UpdateNavItem({ collapsed }: { collapsed: boolean }) {
  const router = useRouter();
  const notice = useUpdateNoticeStore((state) => state.notice);
  const setMobileNavOpen = useNavigationStore((state) => state.setMobileNavOpen);

  if (!notice?.is_update_available || !notice.latest_version) return null;
  const isSecurity = notice.is_security_update;

  return (
    <NavItem
      id="nav-update"
      icon={
        isSecurity
          ? <ShieldAlert className="w-5 h-5" aria-hidden="true" />
          : <CircleArrowUp className="w-5 h-5" aria-hidden="true" />
      }
      label={`Update to ${notice.latest_version}`}
      detail={isSecurity ? "Security update" : undefined}
      tone={isSecurity ? "warning" : "info"}
      leavesPage
      onClick={() => {
        // The drawer closes when the page changes, which it does not from
        // Settings > Updates itself.
        setMobileNavOpen(false);
        router.push(UPDATES_HREF);
      }}
      collapsed={collapsed}
    />
  );
}
