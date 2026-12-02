// @vitest-environment node
import { readdirSync, readFileSync } from "node:fs";
import path from "node:path";

import { describe, expect, it } from "vitest";

import { isSafeLinkHref } from "./SafeLink";

const SRC = path.resolve(__dirname, "..");

function sourceFiles(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) return sourceFiles(full);
    return /\.tsx?$/.test(entry.name) && !/\.test\.tsx?$/.test(entry.name) ? [full] : [];
  });
}

describe("isSafeLinkHref", () => {
  it("accepts absolute http, https and mailto addresses", () => {
    expect(isSafeLinkHref("https://example.com/plan")).toBe(true);
    expect(isSafeLinkHref("http://example.com")).toBe(true);
    expect(isSafeLinkHref("HTTPS://EXAMPLE.COM")).toBe(true);
    expect(isSafeLinkHref("mailto:alice@example.com")).toBe(true);
  });

  it("reads the scheme as a browser does", () => {
    // A browser drops leading control characters and spaces, and tabs and
    // newlines anywhere, before it reads the scheme.
    expect(isSafeLinkHref(" \u0001java\tscript:void(0)")).toBe(false);
    expect(isSafeLinkHref("\u0000https://example.com")).toBe(true);
  });

  it("refuses every other scheme, relative paths and non-strings", () => {
    for (const href of [
      "javascript:void(0)",
      "data:text/html,hello",
      "vbscript:x",
      "file:///etc/hosts",
      "tel:+441632960000",
      "ftp://files.example.com",
      "/settings/profile",
      "//example.com/plan",
      "example.com",
      "",
    ]) {
      expect(isSafeLinkHref(href), href).toBe(false);
    }
    expect(isSafeLinkHref(null)).toBe(false);
    expect(isSafeLinkHref(undefined)).toBe(false);
    expect(isSafeLinkHref(42)).toBe(false);
  });
});

describe("SafeLink in every editor", () => {
  it("replaces StarterKit's link wherever an editor is created", () => {
    // StarterKit's own link keeps the rel, target and class a parsed <a>
    // brings, so an editor that keeps it would undo SafeLink.
    const editors = sourceFiles(SRC).filter((file) =>
      /\buseEditor\(|\bnew Editor\(/.test(readFileSync(file, "utf8")),
    );
    const without = editors
      .filter((file) => {
        const text = readFileSync(file, "utf8");
        return /\bStarterKit\b/.test(text) && !(/\blink:\s*false\b/.test(text) && /\bSafeLink\.configure\(/.test(text));
      })
      .map((file) => path.relative(SRC, file));

    expect(editors.length).toBeGreaterThanOrEqual(2);
    expect(without).toEqual([]);
  });
});
