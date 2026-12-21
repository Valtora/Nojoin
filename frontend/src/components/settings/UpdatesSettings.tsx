import { ButtonBase } from "@/components/ui/nativeBases";
import { useEffect, useId, useState, type ReactNode } from "react";
import { formatDistanceToNow } from "date-fns";
import { ChevronRight, ExternalLink, RefreshCw } from "lucide-react";

import MarkdownBubble from "@/components/MarkdownBubble";
import { getVersion } from "@/lib/api";
import { cn } from "@/lib/cn";
import { prepareReleaseNotes } from "@/lib/releaseNotes";
import { formatTimeZoneDate } from "@/lib/timezone";
import { useUpdateNoticeStore } from "@/lib/updateNoticeStore";
import { useUserTimeZone } from "@/lib/useUserTimeZone";
import type { ReleaseInfo, UpdateStatus, VersionInfo } from "@/types";
import SettingsBlock from "./SettingsBlock";
import SettingsCallout from "./SettingsCallout";
import SettingsCard from "./SettingsCard";
import { useSettingsContext } from "./SettingsProvider";
import SettingsRow from "./SettingsRow";
import SettingsStatusBadge, {
  type SettingsStatusBadgeTone,
} from "./SettingsStatusBadge";
import { SETTINGS_BUTTON_SECONDARY } from "./settingsControls";
import { loadingButtonProps } from "@/components/ui/loadingButton";

const RELEASES_PAGE_URL = "https://github.com/Valtora/Nojoin/releases";
const DEPLOYMENT_GUIDE_URL =
  "https://github.com/Valtora/Nojoin/blob/main/docs/DEPLOYMENT.md";

// As the release notes' Upgrade section and the deployment guide give them. The
// stack stops before the new version starts, so no worker from the old release
// runs against the migrated database.
const UPGRADE_COMMANDS = [
  "git pull",
  "docker compose pull",
  "docker compose down",
  "docker compose up -d",
].join("\n");

const NOTES_CLASS =
  "prose prose-sm dark:prose-invert max-w-none focus:outline-none prose-headings:text-foreground prose-h3:text-sm prose-h3:font-semibold prose-h4:text-sm prose-p:text-contrast-muted prose-li:text-contrast-muted prose-li:my-1 prose-code:before:content-none prose-code:after:content-none";
const NOTES_LINK_CLASS =
  "text-action-text underline underline-offset-2 hover:text-action-text-hover";

const LINK_CLASS =
  "inline-flex items-center gap-1.5 rounded-sm text-sm font-medium text-action-text hover:text-action-text-hover focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus-ring";

function parseDate(value: string | null | undefined): Date | null {
  if (!value) {
    return null;
  }
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}

function describePublished(value: string | null | undefined, timeZone: string): string {
  const date = parseDate(value);
  if (!date) {
    return "Publish date unavailable";
  }
  return `${formatTimeZoneDate(date, timeZone, "d MMM yyyy")}, ${formatDistanceToNow(date, { addSuffix: true })}`;
}

const STATUS: Record<
  UpdateStatus,
  { label: string; tone: SettingsStatusBadgeTone; copy: string }
> = {
  current: {
    label: "Up to date",
    tone: "success",
    copy: "This is the latest published release.",
  },
  "update-available": {
    label: "Update available",
    tone: "warning",
    copy: "A newer release has been published.",
  },
  ahead: {
    label: "Ahead of release",
    tone: "info",
    copy: "This build is newer than the latest published release.",
  },
  unknown: {
    label: "Status unavailable",
    tone: "neutral",
    copy: "The latest release could not be checked.",
  },
};

/** For whoever can act on it, in place of the ordinary "Update available". */
const SECURITY_UPDATE_STATUS = {
  label: "Security update available",
  tone: "warning",
  copy: "A newer release has been published, and updating to it brings in a security fix. Update as soon as you can.",
} as const;

/**
 * A button that shows and hides its content. The content renders only while
 * open, so a long release history does not build an editor per release.
 */
function Disclosure({
  summary,
  defaultOpen = false,
  className,
  children,
}: {
  summary: ReactNode;
  defaultOpen?: boolean;
  className?: string;
  children: ReactNode;
}) {
  const [open, setOpen] = useState(defaultOpen);
  const contentId = useId();

  return (
    <div className={className}>
      <ButtonBase
        type="button"
        aria-expanded={open}
        aria-controls={contentId}
        onClick={() => setOpen((value) => !value)}
        className="flex w-full items-center gap-2 rounded-lg py-1 text-left focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus-ring"
      >
        <ChevronRight
          className={cn(
            "h-4 w-4 shrink-0 contrast-icon-muted transition-transform",
            open && "rotate-90",
          )}
          aria-hidden="true"
        />
        {summary}
      </ButtonBase>
      {open && (
        <div id={contentId} className="mt-3 pl-6">
          {children}
        </div>
      )}
    </div>
  );
}

/** Part of a release's notes that stays closed until chosen. */
function FoldedNotes({ title, content }: { title: string; content: string }) {
  return (
    <Disclosure
      summary={
        <span className="text-sm font-medium text-foreground">{title}</span>
      }
    >
      <MarkdownBubble
        content={content}
        className={NOTES_CLASS}
        linkClassName={NOTES_LINK_CLASS}
        html={false}
      />
    </Disclosure>
  );
}

function ReleaseNotes({ release }: { release: ReleaseInfo }) {
  if (!release.body?.trim()) {
    return (
      <p className="text-sm contrast-helper">
        No notes were published with this release.
      </p>
    );
  }

  const { images, notes, commits } = prepareReleaseNotes(release.body);

  return (
    <div className="space-y-4">
      <MarkdownBubble
        content={notes}
        className={NOTES_CLASS}
        linkClassName={NOTES_LINK_CLASS}
        html={false}
      />
      {images && <FoldedNotes title="Container images" content={images} />}
      {commits && <FoldedNotes title="Commits" content={commits} />}
      <a
        href={release.html_url}
        target="_blank"
        rel="noopener noreferrer"
        className={LINK_CLASS}
      >
        <ExternalLink className="h-4 w-4" aria-hidden="true" />
        View {release.tag_name} on GitHub
      </a>
    </div>
  );
}

export default function UpdatesSettings() {
  const { isAdmin } = useSettingsContext();
  const timeZone = useUserTimeZone();
  const [versionInfo, setVersionInfo] = useState<VersionInfo | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const loadVersionInfo = async (isRefresh = false) => {
    if (isRefresh) {
      setRefreshing(true);
    } else {
      setLoading(true);
    }

    try {
      const data = await getVersion({ refresh: isRefresh });
      setVersionInfo(data);
      setError(null);
      // So the navigation says what this page does, after an upgrade or a
      // release that Check for updates found.
      void useUpdateNoticeStore.getState().check();
    } catch (fetchError: unknown) {
      console.error("Failed to fetch update metadata", fetchError);
      setError("Could not reach the release information.");
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  };

  useEffect(() => {
    void loadVersionInfo();
  }, []);

  const refreshButton = (
    <ButtonBase
      data-ui-fill="card"
      data-ui-hover="inset"
      data-ui-active="inset"
      data-ui-border="full"
      chrome="action"
      type="button"
      {...loadingButtonProps(refreshing, undefined, () => void loadVersionInfo(true))}
      className={SETTINGS_BUTTON_SECONDARY}
    >
      <RefreshCw
        className={cn("h-4 w-4", refreshing && "animate-spin")}
        aria-hidden="true"
      />
      {refreshing ? "Checking..." : "Check for updates"}
    </ButtonBase>
  );

  if (loading) {
    return (
      <SettingsCallout tone="neutral">
        <div className="flex items-center gap-3">
          <RefreshCw className="h-4 w-4 animate-spin" aria-hidden="true" />
          Loading release information...
        </div>
      </SettingsCallout>
    );
  }

  if (error || !versionInfo) {
    return (
      <SettingsCallout tone="error" title="Release information unavailable">
        <div className="space-y-3">
          <p>{error || "Could not reach the release information."} Check that this server can reach GitHub, then try again.</p>
          {refreshButton}
        </div>
      </SettingsCallout>
    );
  }

  const status =
    isAdmin && versionInfo.is_security_update
      ? SECURITY_UPDATE_STATUS
      : STATUS[versionInfo.update_status] ?? STATUS.unknown;
  const releases = versionInfo.releases ?? [];

  return (
    <>
      <SettingsCard
        id="updates-overview"
        title="Version"
        headerAside={refreshButton}
      >
        <SettingsRow
          label="Installed"
          description={status.copy}
          badge={
            <SettingsStatusBadge tone={status.tone}>
              {status.label}
            </SettingsStatusBadge>
          }
        >
          <p className="text-sm font-semibold tabular-nums text-foreground @min-[26rem]:text-right">
            {versionInfo.current_version}
          </p>
        </SettingsRow>

        <SettingsRow
          label="Latest release"
          description={
            versionInfo.latest_version
              ? `Published ${describePublished(versionInfo.latest_published_at, timeZone)}.`
              : "Not available."
          }
        >
          <p className="text-sm font-semibold tabular-nums text-foreground @min-[26rem]:text-right">
            {versionInfo.latest_version ?? "Unknown"}
          </p>
        </SettingsRow>

        {isAdmin && (
          <SettingsBlock
            id="updates-upgrade"
            label="How to upgrade"
            description={
              <>
                Make a backup first: the setup account has it under Settings
                &gt; Backup and restore. Then run these in the folder that holds{" "}
                <code className="whitespace-nowrap font-mono">docker-compose.yml</code>.
                If you build from source, run{" "}
                <code className="whitespace-nowrap font-mono">docker compose build</code>{" "}
                in place of{" "}
                <code className="whitespace-nowrap font-mono">docker compose pull</code>.
              </>
            }
          >
            <div className="space-y-3">
              <pre className="settings-inset relative overflow-x-auto rounded-lg px-4 py-3 font-mono text-sm text-foreground">
                {UPGRADE_COMMANDS}
              </pre>
              <a
                href={DEPLOYMENT_GUIDE_URL}
                target="_blank"
                rel="noopener noreferrer"
                className={LINK_CLASS}
              >
                <ExternalLink className="h-4 w-4" aria-hidden="true" />
                Deployment guide
              </a>
            </div>
          </SettingsBlock>
        )}
      </SettingsCard>

      <SettingsCard
        id="updates-release-notes"
        title="Release notes"
        description="From GitHub Releases. The installed and latest releases are open."
        headerAside={
          <a
            href={RELEASES_PAGE_URL}
            target="_blank"
            rel="noopener noreferrer"
            className={SETTINGS_BUTTON_SECONDARY}
          >
            <ExternalLink className="h-4 w-4" aria-hidden="true" />
            All releases
          </a>
        }
      >
        {releases.length > 0 ? (
          releases.map((release) => {
            const isInstalled = release.version === versionInfo.current_version;
            const isLatest = release.version === versionInfo.latest_version;

            return (
              <SettingsBlock key={release.tag_name}>
                <Disclosure
                  defaultOpen={isInstalled || isLatest}
                  summary={
                    <span className="flex min-w-0 flex-1 flex-wrap items-center gap-x-3 gap-y-1">
                      <span className="text-sm font-semibold text-foreground">
                        {release.tag_name}
                      </span>
                      {isInstalled && (
                        <SettingsStatusBadge tone="success">
                          Installed
                        </SettingsStatusBadge>
                      )}
                      {isLatest && (
                        <SettingsStatusBadge tone="info">Latest</SettingsStatusBadge>
                      )}
                      {release.is_security && (
                        <SettingsStatusBadge tone="warning">
                          Security update
                        </SettingsStatusBadge>
                      )}
                      <span className="text-xs contrast-helper">
                        {describePublished(release.published_at, timeZone)}
                      </span>
                    </span>
                  }
                >
                  <ReleaseNotes release={release} />
                </Disclosure>
              </SettingsBlock>
            );
          })
        ) : (
          <SettingsBlock>
            <p className="text-sm contrast-helper">
              No release history is available. This server may not be able to
              reach GitHub.
            </p>
          </SettingsBlock>
        )}
      </SettingsCard>
    </>
  );
}
