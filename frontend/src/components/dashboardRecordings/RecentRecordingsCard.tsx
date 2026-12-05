"use client";

import { SurfaceBase } from '@/components/ui/SurfaceBase';
import Link from "next/link";
import { Mic } from "lucide-react";

import { StatusBadge } from "@/components/ui/Badge";
import TagChips from "@/components/TagChips";
import { useCapture } from "@/lib/capture/CaptureProvider";
import { formatTimeZoneDate } from "@/lib/timezone";
import { parseServerTimestamp } from "@/lib/serverTimestamp";
import { recordingGistLabel } from "@/lib/recordingPresentation";
import { Recording, RecordingStatus } from "@/types";
import RecordingAttentionBadge from "../RecordingAttentionBadge";

interface RecentRecordingsCardProps {
  recordings: Recording[];
  timeZone: string;
}

const formatDuration = (seconds?: number): string | null => {
  if (!seconds || seconds <= 0) return null;
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  return `${hours}h ${minutes % 60}m`;
};

/**
 * The last handful of recordings, with a click through to the detail view.
 *
 * The caller hides this module when the list is empty, which is why there is no
 * empty state here.
 */
export default function RecentRecordingsCard({
  recordings,
  timeZone,
}: RecentRecordingsCardProps) {
  const { ownedRecordingId } = useCapture();
  return (
    <SurfaceBase data-ui-fill="card" data-ui-border="full" kind="card" className="density-surface flex h-full min-h-0 flex-col border border-surface-border bg-surface-card shadow-card">
      <div className="flex items-center gap-3">
        <Mic className="h-5 w-5 shrink-0 text-action-text" />
        <h2 className="text-base font-semibold text-foreground">Recent Meetings</h2>
      </div>

      <ul className="relative mt-4 min-h-0 flex-1 space-y-2 overflow-y-auto">
        {recordings.map((recording) => {
          const duration = formatDuration(recording.duration_seconds);
          const createdAt = parseServerTimestamp(recording.created_at);

          return (
            <li key={recording.id}>
              <Link
                href={`/recordings/${recording.id}`}
                title={recordingGistLabel(recording)}
                className="density-surface-panel flex flex-wrap items-center gap-3 bg-surface-inset px-3 py-2.5 transition-colors hover:bg-action-tint focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus-ring"
              >
                <span className="min-w-0 grow basis-40">
                  <span className="block truncate text-sm font-medium text-foreground">
                    {recording.name}
                  </span>
                  <span className="mt-0.5 block text-xs text-contrast-helper">
                    {createdAt ? formatTimeZoneDate(
                      createdAt,
                      timeZone,
                      "d MMM",
                    ) : "Unknown date"}
                    {duration ? ` · ${duration}` : ""}
                  </span>
                  <TagChips tags={recording.tags} limit={2} className="mt-1.5" />
                </span>
                {/* A processed recording carries no badge: ready is the normal
                    state, so a badge here means something went wrong. */}
                <RecordingAttentionBadge
                  recordingId={recording.id}
                  fallback={recording.status !== RecordingStatus.PROCESSED
                    ? <StatusBadge status={recording.status} clientStatus={recording.client_status}
                    capturedHere={recording.id === ownedRecordingId} size="sm" /> : null}
                />
              </Link>
            </li>
          );
        })}
      </ul>
    </SurfaceBase>
  );
}
