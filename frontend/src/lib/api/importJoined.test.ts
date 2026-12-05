import { afterEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  post: vi.fn(),
  get: vi.fn(),
  discardRecordingCapture: vi.fn(),
}));

vi.mock("./client", () => ({
  default: { post: mocks.post, get: mocks.get },
  API_BASE_URL: "/api/v1",
}));

vi.mock("./capture", () => ({
  discardRecordingCapture: mocks.discardRecordingCapture,
}));

import { importAudio } from "./recordings";
import { importJoinedAudio } from "./importJoined";

const MB = 1024 * 1024;

const file = (name: string, size: number, lastModified = 0) => {
  const made = new File(["x"], name, { lastModified });
  Object.defineProperty(made, "size", { value: size });
  return made;
};

/** Answer the joined import's routes; the parts named in `failing` fail. */
const answer = (failing: number[] = []) => {
  mocks.post.mockImplementation(async (url: string, body?: unknown) => {
    if (url.startsWith("/recordings/import/joined/init")) {
      const { files } = body as { files: { part_count: number }[] };
      let sequence = 1;
      return {
        data: {
          recording: { id: "rec-1" },
          files: files.map((item, position) => {
            const layout = { position, first_sequence: sequence, part_count: item.part_count };
            sequence += item.part_count;
            return layout;
          }),
        },
      };
    }
    const sequence = Number(new URL(url, "http://x").searchParams.get("sequence"));
    if (failing.includes(sequence)) throw new Error("Network Error");
    return { data: { recording: { id: "rec-1", status: "QUEUED" }, files: [] } };
  });
};

const urls = () => mocks.post.mock.calls.map(([url]) => String(url));

afterEach(() => {
  vi.clearAllMocks();
});

describe("importJoinedAudio (#993)", () => {
  it("declares the files in order and sends each one's parts from its first sequence", async () => {
    answer();
    const files = [file("one.wav", 25 * MB, 1_000), file("two.mp3", 5 * MB, 2_000)];

    await importJoinedAudio(files, { name: "Weekly sync", tags: ["Sales", "Q4"] });

    const [initUrl, initBody] = mocks.post.mock.calls[0];
    const query = new URL(initUrl, "http://x").searchParams;
    expect(query.get("name")).toBe("Weekly sync");
    expect(query.getAll("tag")).toEqual(["Sales", "Q4"]);
    expect(initBody).toEqual({
      files: [
        {
          filename: "one.wav",
          size_bytes: 25 * MB,
          part_count: 3,
          modified_at: new Date(1_000).toISOString(),
        },
        {
          filename: "two.mp3",
          size_bytes: 5 * MB,
          part_count: 1,
          modified_at: new Date(2_000).toISOString(),
        },
      ],
    });
    const sequences = urls()
      .filter((url) => url.includes("/segment"))
      .map((url) => new URL(url, "http://x").searchParams.get("sequence"));
    expect(sequences).toEqual(["1", "2", "3", "4"]);
    expect(urls().at(-1)).toBe("/recordings/import/joined/finalize?recording_id=rec-1");
  });

  it("leaves out a file that fails to send and joins the rest", async () => {
    answer([2]);
    const onFileFailed = vi.fn();
    const files = [file("one.wav", 15 * MB), file("two.mp3", 5 * MB)];

    await importJoinedAudio(files, { onFileFailed });

    expect(onFileFailed).toHaveBeenCalledTimes(1);
    expect(onFileFailed.mock.calls[0][0]).toBe(0);
    expect(urls()).toContain("/recordings/import/joined/finalize?recording_id=rec-1");
    expect(mocks.discardRecordingCapture).not.toHaveBeenCalled();
  });

  it("discards the import and fails when no file arrives", async () => {
    answer([1, 2]);
    mocks.discardRecordingCapture.mockResolvedValue(undefined);

    await expect(
      importJoinedAudio([file("one.wav", 1), file("two.mp3", 1)]),
    ).rejects.toThrow("Network Error");

    expect(mocks.discardRecordingCapture).toHaveBeenCalledWith("rec-1", "import_failed");
    expect(urls().some((url) => url.includes("finalize"))).toBe(false);
  });
});

describe("importAudio tags (#993)", () => {
  it("puts each tag on the init query", async () => {
    mocks.post.mockResolvedValue({ data: { id: "rec-1" } });

    await importAudio(file("call.wav", 1), { tags: ["Board", "2026"] });

    const query = new URL(mocks.post.mock.calls[0][0], "http://x").searchParams;
    expect(query.get("filename")).toBe("call.wav");
    expect(query.getAll("tag")).toEqual(["Board", "2026"]);
  });
});
