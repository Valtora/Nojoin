import Link from "next/link";
import { useEffect, useState } from "react";
import { getVersion } from "@/lib/api";
import { UPDATES_HREF } from "@/lib/updateNoticeStore";
import { VersionInfo } from "@/types";

export default function VersionTag() {
  const [versionInfo, setVersionInfo] = useState<VersionInfo | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    const fetchVersion = async () => {
      try {
        const data = await getVersion();
        setVersionInfo(data);

            } catch (e: unknown) {
        console.error("Failed to fetch version info", e);
      } finally {
        setLoading(false);
      }
    };
    fetchVersion();
  }, []);

  if (loading) return null;
  if (!versionInfo) return null;

  const isUpdate = versionInfo.update_status === "update-available";
  const currentLabel =
    versionInfo.update_status === "ahead" ? "Ahead" : "Current";

  if (isUpdate && versionInfo.latest_version) {
    return (
      <div className="flex items-center gap-3 text-sm font-medium contrast-helper">
        <span>{versionInfo.current_version} ({currentLabel})</span>
        <span className="w-px h-4 bg-surface-card"></span>
        <Link
          href={UPDATES_HREF}
          className="rounded-sm transition-colors hover:text-contrast-muted hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus-ring"
        >
          {versionInfo.latest_version} (Latest)
        </Link>
      </div>
    );
  }

  return (
    <div
      className="text-sm font-medium contrast-helper"
      title={
        versionInfo.update_status === "ahead" && versionInfo.latest_version
          ? `Latest stable release: ${versionInfo.latest_version}`
          : undefined
      }
    >
      {versionInfo.current_version} ({currentLabel})
    </div>
  );
}
