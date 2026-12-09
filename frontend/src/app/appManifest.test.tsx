// @vitest-environment node

import { existsSync, readFileSync } from "node:fs";
import path from "node:path";

import { isValidElement, type ReactElement, type ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";

import { parseBlock } from "../../scripts/contrast-colour.mjs";

// The layout is only called, never rendered, so its providers can be stubs.
vi.mock("next/headers", () => ({ headers: async () => new Headers() }));
vi.mock("./fonts/geist", () => ({}));
vi.mock("./globals.css", () => ({}));
vi.mock("@/lib/ThemeProvider", () => ({ ThemeProvider: () => null }));
vi.mock("@/components/NotificationToast", () => ({ default: () => null }));
vi.mock("@/components/AuthGuard", () => ({ default: () => null }));
vi.mock("@/components/BackupPoller", () => ({ default: () => null }));
vi.mock("@/components/RestorePoller", () => ({ default: () => null }));
vi.mock("@/components/ViewportDensityProvider", () => ({ ViewportDensityProvider: () => null }));

import RootLayout, { metadata, viewport } from "./layout";

/**
 * Chrome and Edge offer to install a site as an app when it is served over
 * HTTPS and links a manifest with a name, a start URL, a standalone display and
 * 192 and 512 pixel icons. No service worker is needed.
 */
const PUBLIC = path.resolve(__dirname, "../../public");
const MANIFEST_HREF = "/manifest.webmanifest";

interface ManifestIcon {
  src: string;
  sizes: string;
  type: string;
  purpose?: string;
}

const manifest = JSON.parse(readFileSync(path.join(PUBLIC, MANIFEST_HREF), "utf8")) as {
  [field: string]: unknown;
  icons: ManifestIcon[];
};

const tokens = readFileSync(path.join(__dirname, "tokens.css"), "utf8");
const light = parseBlock(tokens, ":root");
const dark = parseBlock(tokens, ".dark");

/** Width, height and whether the PNG has an alpha channel, from its header. */
function png(src: string) {
  const file = path.join(PUBLIC, src);
  expect(existsSync(file), src).toBe(true);
  const bytes = readFileSync(file);
  expect(bytes.subarray(1, 4).toString("latin1"), src).toBe("PNG");
  const colourType = bytes[25];
  return {
    width: bytes.readUInt32BE(16),
    height: bytes.readUInt32BE(20),
    alpha: colourType === 4 || colourType === 6,
  };
}

function elements(node: ReactNode, matches: (element: ReactElement) => boolean): ReactElement[] {
  const found: ReactElement[] = [];
  const visit = (child: ReactNode) => {
    if (Array.isArray(child)) {
      child.forEach(visit);
      return;
    }
    if (!isValidElement(child)) return;
    if (matches(child)) found.push(child);
    visit((child.props as { children?: ReactNode }).children);
  };
  visit(node);
  return found;
}

describe("app manifest", () => {
  it("has what Chrome needs to offer installation", () => {
    expect(manifest.name).toBe("Nojoin");
    expect(manifest.short_name).toBe("Nojoin");
    expect(manifest.id).toBe("/");
    expect(manifest.start_url).toBe("/");
    expect(manifest.scope).toBe("/");
    expect(manifest.display).toBe("standalone");
    expect(manifest).not.toHaveProperty("prefer_related_applications");

    const anySizes = manifest.icons
      .filter((icon) => (icon.purpose ?? "any").split(" ").includes("any"))
      .map((icon) => icon.sizes);
    expect(anySizes).toEqual(expect.arrayContaining(["192x192", "512x512"]));
  });

  it("opens a new window rather than navigating one that may be recording", () => {
    expect(manifest.launch_handler).toEqual({ client_mode: "navigate-new" });
  });

  it("serves every icon at the size it declares", () => {
    for (const icon of manifest.icons) {
      expect(icon.type, icon.src).toBe("image/png");
      const { width, height, alpha } = png(icon.src);
      expect(`${width}x${height}`, icon.src).toBe(icon.sizes);
      // A maskable icon is cropped to the platform's shape, so it fills it.
      if (icon.purpose === "maskable") expect(alpha, icon.src).toBe(false);
    }
  });

  it("takes its colours from the page and the rail", () => {
    // The window shows the page colour until the page paints, and the title
    // bar is chrome, like the rail.
    expect(manifest.background_color).toBe(light.background);
    expect(manifest.theme_color).toBe(light["rail-bg"]);
    expect(viewport.themeColor).toEqual([
      { media: "(prefers-color-scheme: light)", color: light["rail-bg"] },
      { media: "(prefers-color-scheme: dark)", color: dark["rail-bg"] },
    ]);
  });
});

describe("root layout", () => {
  it("links the manifest with credentials", async () => {
    const tree = await RootLayout({ children: null });
    const links = elements(
      tree,
      (element) => element.type === "link" && (element.props as { rel?: string }).rel === "manifest",
    );

    // A proxy with its own sign-in answers a request without cookies with
    // its sign-in page, so the browser must send them for the manifest.
    expect(links.map((link) => link.props)).toEqual([
      { rel: "manifest", href: MANIFEST_HREF, crossOrigin: "use-credentials" },
    ]);
    // metadata.manifest would add a second link, fetched without cookies.
    expect(metadata.manifest).toBeUndefined();
  });

  it("gives iOS an opaque 180 pixel Home Screen icon", () => {
    const icons = metadata.icons as { apple: string };
    expect(png(icons.apple)).toEqual({ width: 180, height: 180, alpha: false });
  });
});
