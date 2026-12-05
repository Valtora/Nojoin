import { describe, expect, it } from "vitest";

import { applyTitlePattern } from "./titlePattern";

const file = (name: string, lastModified: number) => new File(["x"], name, { lastModified });

describe("applyTitlePattern (#993)", () => {
  it("fills a title pattern for each file", () => {
    // 23:30 on 30 Nov in UTC is already 1 Dec in Auckland.
    const recorded = file("standup-part2.m4a", Date.UTC(2026, 10, 30, 23, 30));

    expect(applyTitlePattern("{file} ({n}) {date}", recorded, 1, "UTC")).toBe(
      "standup-part2 (2) 2026-11-30",
    );
    expect(applyTitlePattern("{date}", recorded, 0, "Pacific/Auckland")).toBe("2026-12-01");
    expect(applyTitlePattern("  Board  ", recorded, 0, "UTC")).toBe("Board");
    expect(applyTitlePattern("", recorded, 0, "UTC")).toBe("");
  });
});
