import { afterEach, describe, expect, it, vi } from "vitest";

import { getLanguageOptions, getSettings, importAudio } from "@/lib/api";
import { setCachedUserTimeZone } from "@/lib/timezone";
import type { LanguageRegistry, Settings } from "@/types";

import { withProcessTimeZone } from "@/test/processTimeZone";
import { fireEvent, renderWithProviders, screen } from "@/test/renderWithProviders";

const addNotification = vi.fn();

vi.mock("@/lib/notificationStore", () => ({
  useNotificationStore: () => ({ addNotification }),
}));

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  importAudio: vi.fn(),
  // Pending unless a test answers them: the language field stays hidden.
  getLanguageOptions: vi.fn(() => new Promise(() => {})),
  getSettings: vi.fn(() => new Promise(() => {})),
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
    expect(before()).toBe(false);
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

    fireEvent.click(screen.getByRole("button", { name: /Select date and time/ }));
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
