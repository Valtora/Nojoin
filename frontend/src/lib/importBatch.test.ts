import { describe, expect, it } from "vitest";

import {
  MAX_IMPORT_BATCH_BYTES,
  batchProblem,
  importPartCount,
  sortByFileDate,
} from "./importBatch";

const MB = 1024 * 1024;

const file = (name: string, lastModified: number, size = 1) => {
  const made = new File(["x"], name, { lastModified });
  Object.defineProperty(made, "size", { value: size });
  return made;
};

describe("importBatch (#993)", () => {
  it("orders files by date, oldest first, then by name", () => {
    const items = [
      { file: file("c.wav", 3_000) },
      { file: file("b.wav", 1_000) },
      { file: file("a.wav", 1_000) },
    ];

    expect(sortByFileDate(items).map((item) => item.file.name)).toEqual([
      "a.wav",
      "b.wav",
      "c.wav",
    ]);
  });

  it("sends a file in 10 MB parts", () => {
    expect(importPartCount(1)).toBe(1);
    expect(importPartCount(10 * MB)).toBe(1);
    expect(importPartCount(10 * MB + 1)).toBe(2);
  });

  it("refuses a batch past 20 files or 5 GB", () => {
    const few = Array.from({ length: 20 }, (_, n) => file(`${n}.wav`, n));
    expect(batchProblem(few)).toBeNull();
    expect(batchProblem([...few, file("extra.wav", 0)])).toMatch(/at most 20 files/);
    expect(
      batchProblem([file("a.wav", 0, MAX_IMPORT_BATCH_BYTES), file("b.wav", 0, 1)]),
    ).toMatch(/more than 5 GB/);
  });
});
