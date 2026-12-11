import { afterEach, describe, expect, it, vi } from "vitest";

import { getLanguageOptions, getSettings, importAudio, importJoinedAudio } from "@/lib/api";
import { setCachedUserTimeZone } from "@/lib/timezone";
import type { LanguageRegistry, Settings } from "@/types";

import { withProcessTimeZone } from "@/test/processTimeZone";
import { fireEvent, renderWithProviders, screen, within } from "@/test/renderWithProviders";

const addNotification = vi.fn();

vi.mock("@/lib/notificationStore", () => ({
  useNotificationStore: () => ({ addNotification }),
}));

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  importAudio: vi.fn(),
  importJoinedAudio: vi.fn(),
  // Pending unless a test answers them: the language field stays hidden.
  getLanguageOptions: vi.fn(() => new Promise(() => {})),
  getSettings: vi.fn(() => new Promise(() => {})),
  getTags: vi.fn(() => new Promise(() => {})),
  getRecording: vi.fn(() => new Promise(() => {})),
  getImportFiles: vi.fn(() => new Promise(() => {})),
}));

import ImportAudioModal from "./ImportAudioModal";

const selectFile = (name: string) => {
  const input = document.querySelector<HTMLInputElement>('input[type="file"]');
  if (!input) throw new Error("file input not rendered");
  const file = new File(["x"], name, { type: "application/octet-stream" });
  fireEvent.change(input, { target: { files: [file] } });
};

afterEach(() => {
  vi.clearAllMocks();
});

describe("ImportAudioModal", () => {
  it.each([
    "obs-capture.mkv",
    "voice.mka",
    "screen.mov",
    "old.avi",
    "lecture.m4v",
    "stream.ts",
    "camcorder.MTS",
    "dvd.mpg",
    "dvd.mpeg",
    "phone.3gp",
  ])("accepts the media container %s", (name) => {
    renderWithProviders(<ImportAudioModal isOpen onClose={vi.fn()} />);

    selectFile(name);

    expect(addNotification).not.toHaveBeenCalled();
    expect(screen.getByText(name)).toBeInTheDocument();
  });

  it("asks before the page closes while an import uploads (issue #569)", async () => {
    let finish: () => void = () => {};
    vi.mocked(importAudio).mockImplementation(
      () =>
        new Promise((resolve) => {
          finish = () => resolve({ id: "rec-1" } as never);
        }),
    );
    renderWithProviders(<ImportAudioModal isOpen onClose={vi.fn()} />);
    selectFile("quarterly-review.mp4");

    const before = () => {
      const event = new Event("beforeunload", { cancelable: true });
      window.dispatchEvent(event);
      return event.defaultPrevented;
    };

    expect(before()).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Import Audio" }));
    expect(before()).toBe(true);

    finish();
    await screen.findByText(/success/i);
    // The listener goes in the effect cleanup, which can run after the commit that renders the result.
    await vi.waitFor(() => expect(before()).toBe(false));
  });

  it("still rejects a format the backend cannot import", () => {
    renderWithProviders(<ImportAudioModal isOpen onClose={vi.fn()} />);

    selectFile("slides.pptx");

    expect(addNotification).toHaveBeenCalledWith(
      expect.objectContaining({ type: "error" }),
    );
    expect(screen.queryByText("slides.pptx")).not.toBeInTheDocument();
  });

  it("closes at once, reporting the import, when it unmounts before its success auto-close", async () => {
    vi.mocked(importAudio).mockResolvedValue({ id: "rec-1" } as never);
    const onClose = vi.fn();
    const onSuccess = vi.fn();
    const { unmount } = renderWithProviders(
      <ImportAudioModal isOpen onClose={onClose} onSuccess={onSuccess} />,
    );
    selectFile("standup.wav");
    fireEvent.click(screen.getByRole("button", { name: "Import Audio" }));
    await screen.findByText(/success/i);
    expect(onClose).not.toHaveBeenCalled();

    unmount();

    // Not left to a timer that would outlive the dialog (#1023).
    expect(onSuccess).toHaveBeenCalledOnce();
    expect(onClose).toHaveBeenCalledOnce();
  });

  describe("meeting name (issue #837)", () => {
    const nameField = () => screen.getByLabelText<HTMLInputElement>("Meeting Name");

    const importAndReadName = async () => {
      vi.mocked(importAudio).mockResolvedValue({ id: "rec-1" } as never);
      fireEvent.click(screen.getByRole("button", { name: "Import Audio" }));
      await screen.findByText(/success/i);
      return vi.mocked(importAudio).mock.calls[0][1]?.name;
    };

    it("sends no name when the file's name was left, so the AI title can replace it", async () => {
      renderWithProviders(<ImportAudioModal isOpen onClose={vi.fn()} />);
      selectFile("board-call.mp3");

      expect(nameField().value).toBe("board-call");
      expect(await importAndReadName()).toBeUndefined();
    });

    it("sends a typed name, trimmed, as the user's choice", async () => {
      renderWithProviders(<ImportAudioModal isOpen onClose={vi.fn()} />);
      selectFile("board-call.mp3");

      fireEvent.change(nameField(), { target: { value: "  Budget review  " } });

      expect(await importAndReadName()).toBe("Budget review");
    });

    it("follows the file chosen until a name is typed, then keeps the typed one", () => {
      renderWithProviders(<ImportAudioModal isOpen onClose={vi.fn()} />);
      selectFile("first.mp3");
      fireEvent.click(screen.getByRole("button", { name: "Remove" }));
      selectFile("second.mp3");
      expect(nameField().value).toBe("second");

      fireEvent.change(nameField(), { target: { value: "Budget review" } });
      fireEvent.click(screen.getByRole("button", { name: "Remove" }));
      selectFile("third.mp3");
      expect(nameField().value).toBe("Budget review");
    });

    it("hands an emptied name back to the file", async () => {
      renderWithProviders(<ImportAudioModal isOpen onClose={vi.fn()} />);
      selectFile("first.mp3");
      fireEvent.change(nameField(), { target: { value: "" } });
      fireEvent.click(screen.getByRole("button", { name: "Remove" }));
      selectFile("second.mp3");

      expect(nameField().value).toBe("second");
      expect(await importAndReadName()).toBeUndefined();
    });
  });

  it("imports in the language chosen for the recording", async () => {
    const registry: LanguageRegistry = {
      transcription_languages: [
        { code: "auto", label: "Auto-detect", forced_engines: [] },
        { code: "fr", label: "French", forced_engines: ["whisper", "canary"] },
      ],
      notes_languages: [],
      custom_instruction_max_length: 300,
      engine_capabilities: {
        whisper: { forced_language: true, auto_detect: true, guidance: "" },
        canary: { forced_language: true, auto_detect: false, guidance: "" },
        parakeet: { forced_language: false, auto_detect: true, guidance: "" },
      },
    };
    vi.mocked(getLanguageOptions).mockResolvedValue(registry);
    vi.mocked(getSettings).mockResolvedValue({
      transcription_backend: "whisper",
    } as Settings);
    vi.mocked(importAudio).mockResolvedValue({ id: "rec-1" } as never);
    renderWithProviders(<ImportAudioModal isOpen onClose={vi.fn()} />);
    selectFile("board.mp3");

    fireEvent.change(await screen.findByLabelText("Language"), {
      target: { value: "fr" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Import Audio" }));

    await screen.findByText(/success/i);
    expect(vi.mocked(importAudio).mock.calls[0][1]).toMatchObject({
      transcriptionLanguage: "fr",
    });
  });
});

describe("ImportAudioModal recording date", () => {
  const audio = (name: string, lastModified: number) =>
    new File(["x"], name, { type: "application/octet-stream", lastModified });
  const choose = (file: File) => {
    const input = document.querySelector<HTMLInputElement>('input[type="file"]');
    if (!input) throw new Error("file input not rendered");
    fireEvent.change(input, { target: { files: [file] } });
  };
  const monday = Date.UTC(2026, 10, 30, 9, 0);
  const tuesday = Date.UTC(2026, 11, 1, 14, 0);

  it("dates a single file by its last-modified time, as a batch does", async () => {
    vi.mocked(importAudio).mockResolvedValue({ id: "rec-1" } as never);
    renderWithProviders(<ImportAudioModal isOpen onClose={vi.fn()} />);
    choose(audio("standup.wav", monday));

    fireEvent.click(screen.getByRole("button", { name: "Import Audio" }));

    await screen.findByText(/success/i);
    expect(vi.mocked(importAudio).mock.calls[0][1]?.recordedAt?.getTime()).toBe(monday);
  });

  it("follows the file chosen until a date is picked", () => {
    renderWithProviders(<ImportAudioModal isOpen onClose={vi.fn()} />);
    choose(audio("first.wav", monday));
    const picker = () => screen.getByRole("button", { name: /2026 \d+:\d+ (AM|PM)/ });
    const first = picker().textContent;

    fireEvent.click(screen.getByRole("button", { name: "Remove" }));
    choose(audio("second.wav", tuesday));
    const second = picker().textContent;
    expect(second).not.toBe(first);

    fireEvent.click(picker());
    const day = document.querySelector(
      ".react-datepicker__day--015:not(.react-datepicker__day--outside-month)",
    );
    if (!day) throw new Error("the 15th not shown");
    fireEvent.click(day);
    const picked = picker().textContent;
    expect(picked).not.toBe(second);
    fireEvent.click(screen.getByRole("button", { name: "Remove" }));
    choose(audio("third.wav", monday));

    expect(picker().textContent).toBe(picked);
  });
});

describe("ImportAudioModal recording date in a browser zone that differs from the setting", () => {
  withProcessTimeZone("America/New_York");

  afterEach(() => {
    vi.useRealTimers();
  });

  it("reads the date and time picked as the setting's wall clock", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-10-20T15:00:00Z"));
    setCachedUserTimeZone("Asia/Tokyo");
    vi.mocked(importAudio).mockResolvedValue({ id: "rec-1" } as never);
    renderWithProviders(<ImportAudioModal isOpen onClose={vi.fn()} />);
    selectFile("board.mp3");
    expect(screen.getByText(/^In Asia\/Tokyo\./)).toBeInTheDocument();

    // It starts at the file's date (now, for this file), on Tokyo's clock.
    fireEvent.click(screen.getByRole("button", { name: /October 21, 2026 12:00 AM/ }));
    const day = document.querySelector(
      ".react-datepicker__day--027:not(.react-datepicker__day--outside-month)",
    );
    if (!day) throw new Error("27 October not shown");
    fireEvent.click(day);
    const time = Array.from(document.querySelectorAll(".react-datepicker__time-list-item"))
      .find((item) => item.textContent === "10:00 AM");
    if (!time) throw new Error("10:00 AM not offered");
    fireEvent.click(time);
    expect(screen.getByRole("button", { name: /October 27, 2026 10:00 AM/ })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Import Audio" }));

    await screen.findByText(/success/i);
    // 10:00 in Tokyo is 01:00 UTC; read in New York it would be 14:00 UTC.
    expect(vi.mocked(importAudio).mock.calls[0][1]?.recordedAt?.toISOString())
      .toBe("2026-10-27T01:00:00.000Z");
  });
});

describe("ImportAudioModal and the terms of use (#1004)", () => {
  const refusal = Object.assign(new Error("Request failed with status code 403"), {
    response: {
      status: 403,
      data: { detail: { code: "legal_acceptance_required", message: "Accept first." } },
    },
  });

  it("closes for the notice instead of reporting an error", async () => {
    vi.mocked(importAudio).mockRejectedValue(refusal);
    const onClose = vi.fn();
    renderWithProviders(<ImportAudioModal isOpen onClose={onClose} />);
    selectFile("standup.wav");

    fireEvent.click(screen.getByRole("button", { name: "Import Audio" }));

    await vi.waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(addNotification).not.toHaveBeenCalled();
  });
});

// The API can refuse with a detail that is not text: a list from request
// validation (a 422) or a coded object. The toast renders only text (#1008).
describe("ImportAudioModal and an error detail that is not text", () => {
  const failed = (status: number, detail: unknown) =>
    Object.assign(new Error(`Request failed with status code ${status}`), {
      response: { status, data: { detail } },
    });

  it.each([
    [
      "a request validation list",
      failed(422, [
        { loc: ["query", "max_speakers"], msg: "Input should be less than or equal to 50", type: "less_than_equal" },
      ]),
      "max speakers: Input should be less than or equal to 50",
    ],
    [
      "a coded object",
      failed(409, { code: "example_refusal", message: "This import was refused." }),
      "This import was refused.",
    ],
    [
      "a list with no message in it",
      failed(422, [{ loc: ["query", "max_speakers"], type: "missing" }]),
      "Upload failed. Please try again.",
    ],
  ])("reports %s as readable text", async (_shape, error, message) => {
    vi.mocked(importAudio).mockRejectedValue(error);
    renderWithProviders(<ImportAudioModal isOpen onClose={vi.fn()} />);
    selectFile("standup.wav");

    fireEvent.click(screen.getByRole("button", { name: "Import Audio" }));

    await vi.waitFor(() =>
      expect(addNotification).toHaveBeenCalledWith({ type: "error", message }),
    );
  });
});

describe("ImportAudioModal with several files (#993)", () => {
  const audio = (name: string, lastModified: number) =>
    new File(["x"], name, { type: "application/octet-stream", lastModified });

  const choose = (files: File[], input?: HTMLInputElement | null) => {
    const target = input ?? document.querySelector<HTMLInputElement>('input[type="file"]');
    if (!target) throw new Error("file input not rendered");
    fireEvent.change(target, { target: { files } });
  };

  const listed = () =>
    within(screen.getByRole("list", { name: "Files to import" }))
      .getAllByRole("listitem")
      .map((row) => row.querySelector("p")?.textContent);

  const three = () => [audio("c.wav", 3_000), audio("a.mp3", 1_000), audio("b.m4a", 2_000)];

  it("makes a batch of the files, oldest first", () => {
    renderWithProviders(<ImportAudioModal isOpen onClose={vi.fn()} />);

    choose(three());

    expect(listed()).toEqual(["a.mp3", "b.m4a", "c.wav"]);
    expect(screen.getByRole("button", { name: "Import 3 Files" })).toBeEnabled();
    expect(screen.getByRole("switch", { name: "Join into one recording" })).not.toBeChecked();
  });

  it("imports each file as its own recording, with its date, the tags and the title", async () => {
    vi.mocked(importAudio).mockImplementation(async (file: File) => ({ id: `rec-${file.name}` }) as never);
    const onSuccess = vi.fn();
    renderWithProviders(<ImportAudioModal isOpen onClose={vi.fn()} onSuccess={onSuccess} />);
    choose(three());

    fireEvent.change(screen.getByLabelText("Meeting Names"), { target: { value: "Sync {n}" } });
    const tags = screen.getByLabelText("Tags");
    fireEvent.change(tags, { target: { value: "Sales" } });
    fireEvent.keyDown(tags, { key: "Enter" });
    fireEvent.click(screen.getByRole("button", { name: "Import 3 Files" }));

    await screen.findByRole("button", { name: "Done" });
    expect(vi.mocked(importAudio).mock.calls.map(([file, options]) => [
      file.name,
      options?.name,
      options?.recordedAt?.getTime(),
      options?.tags,
    ])).toEqual([
      ["a.mp3", "Sync 1", 1_000, ["Sales"]],
      ["b.m4a", "Sync 2", 2_000, ["Sales"]],
      ["c.wav", "Sync 3", 3_000, ["Sales"]],
    ]);
    expect(onSuccess).toHaveBeenCalledTimes(3);
    expect(onSuccess).toHaveBeenCalledWith({ tags: ["Sales"] });
  });

  it("carries on past a file that fails, and sends it again on request", async () => {
    vi.mocked(importAudio).mockImplementation(async (file: File) => {
      if (file.name === "b.m4a" && vi.mocked(importAudio).mock.calls.length === 2) {
        throw new Error("Network Error");
      }
      return { id: `rec-${file.name}` } as never;
    });
    renderWithProviders(<ImportAudioModal isOpen onClose={vi.fn()} />);
    choose(three());

    fireEvent.click(screen.getByRole("button", { name: "Import 3 Files" }));
    const retry = await screen.findByRole("button", { name: "Try b.m4a again" });
    expect(vi.mocked(importAudio)).toHaveBeenCalledTimes(3);
    expect(screen.getByText(/Upload failed/)).toBeInTheDocument();

    fireEvent.click(retry);

    await vi.waitFor(() => expect(vi.mocked(importAudio)).toHaveBeenCalledTimes(4));
    expect(vi.mocked(importAudio).mock.calls[3][0].name).toBe("b.m4a");
    await vi.waitFor(() =>
      expect(screen.queryByRole("button", { name: "Try b.m4a again" })).not.toBeInTheDocument(),
    );
  });

  it("joins the files in the order chosen", async () => {
    vi.mocked(importJoinedAudio).mockResolvedValue({
      recording: { id: "rec-1", name: "a", status: "QUEUED", processing_step: "Joining files..." },
      files: [],
    } as never);
    renderWithProviders(<ImportAudioModal isOpen onClose={vi.fn()} />);
    choose(three());

    fireEvent.click(screen.getByRole("switch", { name: "Join into one recording" }));
    fireEvent.click(screen.getByRole("button", { name: "Move c.wav up" }));
    expect(listed()).toEqual(["a.mp3", "c.wav", "b.m4a"]);
    fireEvent.click(screen.getByRole("button", { name: "Join 3 Files" }));

    await screen.findByRole("button", { name: "Done" });
    const [files, options] = vi.mocked(importJoinedAudio).mock.calls[0];
    expect(files.map((file) => file.name)).toEqual(["a.mp3", "c.wav", "b.m4a"]);
    expect(options?.name).toBeUndefined();
    expect(vi.mocked(importAudio)).not.toHaveBeenCalled();
    expect(screen.getByText("Joining files...")).toBeInTheDocument();
  });

  it("goes back to the single view when one file is left", () => {
    renderWithProviders(<ImportAudioModal isOpen onClose={vi.fn()} />);
    choose([audio("a.mp3", 1_000), audio("b.m4a", 2_000)]);

    fireEvent.click(screen.getByRole("button", { name: "Remove a.mp3" }));

    expect(screen.getByRole("button", { name: "Import Audio" })).toBeEnabled();
    expect(screen.getByText("b.m4a")).toBeInTheDocument();
  });

  it.each([
    ["a name", "Budget review", "Budget review", "Budget review"],
    ["a pattern, filled in for the file left", "{file} notes", "b notes", "b notes"],
    ["no name, so the file names it", "", "b", undefined],
  ])("keeps %s typed in the batch when one file is left (#1141 review)", async (_case, typed, shown, sent) => {
    vi.mocked(importAudio).mockResolvedValue({ id: "rec-1" } as never);
    renderWithProviders(<ImportAudioModal isOpen onClose={vi.fn()} />);
    choose([audio("a.mp3", 1_000), audio("b.m4a", 2_000)]);
    fireEvent.change(screen.getByLabelText("Meeting Names"), { target: { value: typed } });

    fireEvent.click(screen.getByRole("button", { name: "Remove a.mp3" }));

    expect(screen.getByLabelText<HTMLInputElement>("Meeting Name").value).toBe(shown);
    fireEvent.click(screen.getByRole("button", { name: "Import Audio" }));
    await screen.findByText(/success/i);
    expect(vi.mocked(importAudio).mock.calls[0][1]).toMatchObject({
      name: sent,
      recordedAt: new Date(2_000),
    });
  });

  it("makes a batch of more files added to the one chosen", () => {
    renderWithProviders(<ImportAudioModal isOpen onClose={vi.fn()} />);
    choose([audio("a.mp3", 1_000)]);

    choose([audio("b.m4a", 2_000)], screen.getByLabelText("Add more files", { selector: "input" }));

    expect(listed()).toEqual(["a.mp3", "b.m4a"]);
  });

  it("replaces the one file chosen with another, as before", () => {
    renderWithProviders(<ImportAudioModal isOpen onClose={vi.fn()} />);
    choose([audio("a.mp3", 1_000)]);

    choose([audio("b.m4a", 2_000)]);

    expect(screen.getByText("b.m4a")).toBeInTheDocument();
    expect(screen.queryByText("a.mp3")).not.toBeInTheDocument();
  });

  it("will not start a batch of more than 20 files", () => {
    renderWithProviders(<ImportAudioModal isOpen onClose={vi.fn()} />);

    choose(Array.from({ length: 21 }, (_, n) => audio(`part-${n}.wav`, n)));

    expect(screen.getByText(/at most 20 files/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Import 21 Files" })).toBeDisabled();
  });

  it("asks before the page closes while a batch uploads, and stays open after", async () => {
    let finish: () => void = () => {};
    vi.mocked(importAudio).mockImplementation(
      () =>
        new Promise((resolve) => {
          finish = () => resolve({ id: "rec-1" } as never);
        }),
    );
    const onClose = vi.fn();
    renderWithProviders(<ImportAudioModal isOpen onClose={onClose} />);
    choose([audio("a.mp3", 1_000), audio("b.m4a", 2_000)]);
    const before = () => {
      const event = new Event("beforeunload", { cancelable: true });
      window.dispatchEvent(event);
      return event.defaultPrevented;
    };

    fireEvent.click(screen.getByRole("button", { name: "Import 2 Files" }));
    expect(before()).toBe(true);
    finish();
    await vi.waitFor(() => expect(vi.mocked(importAudio)).toHaveBeenCalledTimes(2));
    finish();

    await screen.findByRole("button", { name: "Done" });
    await vi.waitFor(() => expect(before()).toBe(false));
    expect(onClose).not.toHaveBeenCalled();
  });
});
