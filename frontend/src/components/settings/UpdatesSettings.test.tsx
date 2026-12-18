import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "@testing-library/react";

import { setCachedUserTimeZone } from "@/lib/timezone";
import { withProcessTimeZone } from "@/test/processTimeZone";
import type { ReleaseInfo, VersionInfo } from "@/types";

const context = { isAdmin: false };
vi.mock("./SettingsProvider", () => ({
  useSettingsContext: () => context,
}));

const getVersion = vi.fn();
const getUpdateNotice = vi.fn();
vi.mock("@/lib/api", () => ({
  getVersion: (...args: unknown[]) => getVersion(...args),
  getUpdateNotice: (...args: unknown[]) => getUpdateNotice(...args),
}));

import UpdatesSettings from "./UpdatesSettings";

const body = (version: string) =>
  [
    `## Nojoin ${version}`,
    "",
    "Container images for this release.",
    "",
    `- \`ghcr.io/example/api@sha256:${version}\``,
    "",
    "### Highlights",
    "",
    "<!-- Maintainer: one bullet per item. -->",
    "",
    `- **Headline ${version}.** What changed.`,
  ].join("\n");

const release = (version: string): ReleaseInfo => ({
  version,
  tag_name: `v${version}`,
  name: null,
  html_url: `https://example.test/v${version}`,
  published_at: "2026-10-15T00:00:00Z",
  body: body(version),
  draft: false,
  prerelease: false,
  is_security: false,
  assets: [],
});

const versionInfo: VersionInfo = {
  current_version: "9.2.0",
  latest_version: "9.2.0",
  is_update_available: false,
  update_status: "current",
  is_security_update: false,
  release_url: null,
  latest_published_at: "2026-10-15T00:00:00Z",
  releases: [release("9.2.0"), release("9.1.0")],
};

beforeEach(() => {
  context.isAdmin = false;
  getVersion.mockResolvedValue(versionInfo);
  getUpdateNotice.mockReset().mockResolvedValue(null);
  setCachedUserTimeZone("UTC");
});

describe("UpdatesSettings", () => {
  // Chrome moves focus from a disabled button to the page body, so the button
  // stays enabled while it checks and ignores clicks instead (#614).
  it("keeps focus on Check for updates while it checks", async () => {
    render(<UpdatesSettings />);
    const button = await screen.findByRole("button", { name: "Check for updates" });
    let answer: (value: VersionInfo) => void = () => undefined;
    getVersion.mockImplementationOnce(
      () => new Promise<VersionInfo>((resolve) => (answer = resolve)),
    );
    button.focus();

    fireEvent.click(button);

    const checking = await screen.findByRole("button", { name: "Checking..." });
    expect(checking).toBe(button);
    expect(button).toBeEnabled();
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveFocus();
    fireEvent.click(button);
    expect(getVersion).toHaveBeenCalledTimes(2);

    await act(async () => answer(versionInfo));
    expect(button).toHaveAccessibleName("Check for updates");
    expect(button).toHaveFocus();
  });

  it("renders release notes as formatted text, without the maintainer's comments", async () => {
    render(<UpdatesSettings />);

    const headline = await screen.findByText("Headline 9.2.0.");
    expect(headline.tagName).toBe("STRONG");
    expect(screen.queryByText(/Maintainer/)).toBeNull();
    expect(screen.queryByText(/\*\*/)).toBeNull();
  });

  it("keeps older releases collapsed until opened", async () => {
    render(<UpdatesSettings />);

    const older = await screen.findByRole("button", { name: /v9\.1\.0/ });
    expect(older.getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByText("Headline 9.1.0.")).toBeNull();

    fireEvent.click(older);

    expect(await screen.findByText("Headline 9.1.0.")).toBeTruthy();
  });

  it("folds the image digests away from the notes", async () => {
    render(<UpdatesSettings />);

    await screen.findByText("Headline 9.2.0.");
    expect(screen.queryByText(/sha256:9\.2\.0/)).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Container images" }));

    expect(await screen.findByText(/sha256:9\.2\.0/)).toBeTruthy();
  });

  it("folds a short body's image digests and commits away from its notes", async () => {
    const short = [
      "## Nojoin 9.3.0",
      "",
      "### What's new",
      "",
      "- **Headline 9.3.0.** What changed.",
      "",
      "<details>",
      "<summary>Container images</summary>",
      "",
      "- `ghcr.io/example/api@sha256:9.3.0`",
      "",
      "</details>",
      "",
      "<details>",
      "<summary>Commits</summary>",
      "",
      "- **ui:** Add a tooltip (`ddd4444`)",
      "",
      "</details>",
    ].join("\n");
    getVersion.mockResolvedValue({
      ...versionInfo,
      current_version: "9.3.0",
      latest_version: "9.3.0",
      releases: [{ ...release("9.3.0"), body: short }],
    });
    render(<UpdatesSettings />);

    await screen.findByText("Headline 9.3.0.");
    expect(screen.queryByText(/sha256:9\.3\.0/)).toBeNull();
    expect(screen.queryByText(/ddd4444/)).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Container images" }));
    expect(await screen.findByText(/sha256:9\.3\.0/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Commits" }));
    expect(await screen.findByText(/ddd4444/)).toBeTruthy();
  });

  it("shows the upgrade commands to administrators only", async () => {
    const { unmount } = render(<UpdatesSettings />);
    await screen.findByText("Headline 9.2.0.");
    expect(screen.queryByText("How to upgrade")).toBeNull();
    unmount();

    context.isAdmin = true;
    render(<UpdatesSettings />);

    expect(await screen.findByText("How to upgrade")).toBeTruthy();
    // The release notes' own steps: a backup, then the stack down before up.
    expect(screen.getByText(/^Make a backup first/)).toBeVisible();
    expect(
      screen.getByText(/^git pull/).textContent?.split("\n"),
    ).toEqual(["git pull", "docker compose pull", "docker compose down", "docker compose up -d"]);
  });

  it("badges marked releases and tells administrators the update is a security one", async () => {
    const behind: VersionInfo = {
      ...versionInfo,
      current_version: "9.1.0",
      latest_version: "9.3.0",
      is_update_available: true,
      update_status: "update-available",
      is_security_update: true,
      releases: [
        release("9.3.0"),
        { ...release("9.2.0"), is_security: true },
        release("9.1.0"),
      ],
    };
    getVersion.mockResolvedValue(behind);
    const { unmount } = render(<UpdatesSettings />);

    const marked = await screen.findByRole("button", { name: /v9\.2\.0/ });
    expect(marked).toHaveTextContent("Security update");
    expect(screen.getByRole("button", { name: /v9\.3\.0/ })).not.toHaveTextContent("Security update");
    expect(screen.getByText("Update available")).toBeVisible();
    expect(screen.queryByText("Security update available")).toBeNull();
    unmount();

    context.isAdmin = true;
    render(<UpdatesSettings />);

    expect(await screen.findByText("Security update available")).toBeVisible();
    expect(screen.getByText(/brings in a security fix/)).toBeVisible();
  });

  it("has the navigation ask again, so both say the same", async () => {
    render(<UpdatesSettings />);
    fireEvent.click(await screen.findByRole("button", { name: "Check for updates" }));
    await screen.findByRole("button", { name: "Check for updates" });

    expect(getUpdateNotice).toHaveBeenCalled();
  });
});

describe("UpdatesSettings in a browser zone that differs from the setting", () => {
  withProcessTimeZone("America/New_York");

  it("dates releases in the time-zone setting", async () => {
    setCachedUserTimeZone("Asia/Tokyo");
    render(<UpdatesSettings />);

    // Midnight UTC on 15 October is still the 14th in New York.
    expect(await screen.findByText(/^Published 15 Oct 2026, /)).toBeVisible();
    expect(screen.queryByText(/14 Oct 2026/)).toBeNull();
  });
});
