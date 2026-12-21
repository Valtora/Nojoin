import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { getLanguageOptions, getRecording, getSettings, reprocessRecording } from "@/lib/api";
import type { LanguageRegistry, Recording } from "@/types";

import { act, fireEvent, renderWithProviders, screen } from "@/test/renderWithProviders";

const addNotification = vi.hoisted(() => vi.fn());
vi.mock("@/lib/notificationStore", () => ({
  useNotificationStore: () => ({ addNotification }),
}));

vi.mock("@/lib/api", () => ({
  getLanguageOptions: vi.fn(),
  getRecording: vi.fn(),
  getSettings: vi.fn(),
  reprocessRecording: vi.fn(),
}));

import ReprocessDialog from "./ReprocessDialog";

const registry: LanguageRegistry = {
  transcription_languages: [
    { code: "auto", label: "Auto-detect", forced_engines: [] },
    { code: "fr", label: "French", forced_engines: ["whisper"] },
    { code: "en", label: "English", forced_engines: ["whisper"] },
  ],
  notes_languages: [],
  custom_instruction_max_length: 300,
  engine_capabilities: {
    whisper: { forced_language: true, guidance: "" },
    parakeet: { forced_language: false, guidance: "" },
  },
};

const openDialog = async (currentTranscriptionLanguage: string | null) => {
  vi.mocked(getLanguageOptions).mockResolvedValue(registry);
  vi.mocked(reprocessRecording).mockResolvedValue({ id: "rec-1" } as Recording);
  renderWithProviders(
    <ReprocessDialog
      recordingId="rec-1"
      isOpen
      onClose={vi.fn()}
      currentTranscriptionLanguage={currentTranscriptionLanguage}
    />,
  );
  return (await screen.findByLabelText("Language")) as HTMLSelectElement;
};

const submit = async () => {
  fireEvent.click(screen.getByRole("button", { name: "Reprocess" }));
  await vi.waitFor(() => expect(reprocessRecording).toHaveBeenCalled());
  return vi.mocked(reprocessRecording).mock.calls[0][1];
};

beforeEach(() => {
  vi.mocked(getSettings).mockResolvedValue({});
  // A finished recording's dialog reads whether it used word settling.
  vi.mocked(getRecording).mockResolvedValue({ id: "rec-1", transcript: { segments: [] } } as unknown as Recording);
});

afterEach(() => {
  vi.clearAllMocks();
});

describe("ReprocessDialog language", () => {
  it("opens on the recording's language and sends the one chosen", async () => {
    const select = await openDialog("fr");

    expect(select.value).toBe("fr");
    fireEvent.change(select, { target: { value: "en" } });

    expect(await submit()).toMatchObject({ transcription_language: "en" });
  });

  it("reopens on the language of the recording it now names", async () => {
    vi.mocked(getLanguageOptions).mockResolvedValue(registry);
    const props = {
      recordingId: "rec-1",
      onClose: vi.fn(),
    };
    const { rerender } = renderWithProviders(
      <ReprocessDialog {...props} isOpen currentTranscriptionLanguage={null} />,
    );
    const first = (await screen.findByLabelText("Language")) as HTMLSelectElement;
    fireEvent.change(first, { target: { value: "en" } });

    rerender(
      <ReprocessDialog {...props} isOpen={false} currentTranscriptionLanguage={null} />,
    );
    rerender(<ReprocessDialog {...props} isOpen currentTranscriptionLanguage="fr" />);

    const reopened = (await screen.findByLabelText("Language")) as HTMLSelectElement;
    expect(reopened.value).toBe("fr");
  });

  it("sends null for Your default, so the recording follows the setting again", async () => {
    const select = await openDialog("fr");

    fireEvent.change(select, { target: { value: "" } });

    const body = await submit();
    expect(body).toHaveProperty("transcription_language", null);
  });

  it("sends no language for Parakeet, so the recording keeps its own", async () => {
    await openDialog("fr");

    fireEvent.change(screen.getByLabelText("Transcription engine"), {
      target: { value: "parakeet" },
    });
    expect(screen.queryByLabelText("Language")).toBeNull();

    expect(await submit()).not.toHaveProperty("transcription_language");
  });
});

describe("ReprocessDialog Whisper model size", () => {
  const props = { recordingId: "rec-1", onClose: vi.fn() };

  const modelSize = () =>
    screen.getByLabelText("Whisper Model Size") as HTMLSelectElement;

  it("opens on the installation's model size and sends it", async () => {
    vi.mocked(getSettings).mockResolvedValue({ whisper_model_size: "base" });
    await openDialog(null);

    await vi.waitFor(() => expect(modelSize().value).toBe("base"));
    expect(await submit()).toMatchObject({
      transcription_backend: "whisper",
      whisper_model_size: "base",
    });
  });

  it("reopens on the installation's size after another was picked", async () => {
    vi.mocked(getLanguageOptions).mockResolvedValue(registry);
    vi.mocked(getSettings).mockResolvedValue({ whisper_model_size: "small" });
    const { rerender } = renderWithProviders(<ReprocessDialog {...props} isOpen />);
    await vi.waitFor(() => expect(modelSize().value).toBe("small"));
    fireEvent.change(modelSize(), { target: { value: "large" } });
    expect(modelSize().value).toBe("large");

    rerender(<ReprocessDialog {...props} isOpen={false} />);
    vi.mocked(getSettings).mockResolvedValue({ whisper_model_size: "medium" });
    rerender(<ReprocessDialog {...props} isOpen />);

    await vi.waitFor(() => expect(modelSize().value).toBe("medium"));
  });

  it.each([
    ["an unknown size", () => vi.mocked(getSettings).mockResolvedValue({ whisper_model_size: "huge" })],
    ["no settings", () => vi.mocked(getSettings).mockRejectedValue(new Error("offline"))],
  ])("falls back to Turbo for %s", async (_, arrange) => {
    arrange();
    const quiet = vi.spyOn(console, "error").mockImplementation(() => {});
    await openDialog(null);

    await vi.waitFor(() => expect(getSettings).toHaveBeenCalled());
    expect(modelSize().value).toBe("turbo");
    expect(await submit()).toMatchObject({ whisper_model_size: "turbo" });
    quiet.mockRestore();
  });
});

describe("ReprocessDialog for a failed recording", () => {
  const props = { recordingId: "rec-1", isOpen: true, onClose: vi.fn() };
  const REPLACES = /replaces the current transcript/;

  beforeEach(() => {
    vi.mocked(getLanguageOptions).mockResolvedValue(registry);
    vi.mocked(reprocessRecording).mockResolvedValue({ id: "rec-1" } as Recording);
    vi.mocked(getRecording).mockResolvedValue({ id: "rec-1", transcript: { segments: [] } } as unknown as Recording);
  });

  it("offers a retry, with nothing to warn about when no transcript is shown", async () => {
    renderWithProviders(<ReprocessDialog {...props} failed hasTranscript={false} />);

    expect(await screen.findByRole("dialog", { name: "Retry processing" })).toBeInTheDocument();
    expect(screen.queryByText("Reprocess at higher quality")).toBeNull();
    expect(screen.queryByText(REPLACES)).toBeNull();
    expect(screen.getByText(/Processing runs again on this recording's audio/)).toBeInTheDocument();
  });

  it("still warns when a transcript from an earlier run would be replaced", async () => {
    renderWithProviders(<ReprocessDialog {...props} failed hasTranscript />);

    expect(await screen.findByText(REPLACES)).toBeInTheDocument();
  });

  it("reads nothing when the page says no transcript is shown", async () => {
    renderWithProviders(<ReprocessDialog {...props} failed hasTranscript={false} />);
    await screen.findByLabelText("Language");

    expect(getRecording).not.toHaveBeenCalled();
  });

  // A retry keeps the corrections of a recording that used word settling, as a
  // reprocess does (#1297). The page says a transcript is shown; the rail
  // leaves the dialog to find out.
  it.each([
    ["the page", { hasTranscript: true }],
    ["the rail", {}],
  ])("says a retry from %s keeps the corrections a recording that used word settling has", async (_, shown) => {
    vi.mocked(getRecording).mockResolvedValue({
      id: "rec-1",
      transcript: {
        segments: [{ start: 0, end: 1, speaker: "SPEAKER_00", text: "Hi" }],
        text: "Hi",
        settling_required: true,
      },
    } as unknown as Recording);
    renderWithProviders(<ReprocessDialog {...props} failed {...shown} />);

    await vi.waitFor(() => expect(getRecording).toHaveBeenCalledWith("rec-1"));
    await act(async () => {});
    const warning = screen.getByText(/keeps the corrections, splits and speaker names you made/);
    expect(warning).toHaveTextContent("makes the transcript and speakers for this recording again");
    expect(warning).toHaveTextContent("The meeting notes stay until processing writes new ones");
    expect(screen.queryByText(REPLACES)).toBeNull();
  });

  it("finds out for itself, as the rail needs, and warns until it knows", async () => {
    let answer: (recording: Recording) => void = () => {};
    vi.mocked(getRecording).mockReturnValue(new Promise((resolve) => { answer = resolve; }));
    renderWithProviders(<ReprocessDialog {...props} failed />);

    expect(await screen.findByText(REPLACES)).toBeInTheDocument();
    await act(async () => answer({ id: "rec-1", transcript: { segments: [], text: "" } } as unknown as Recording));
    expect(screen.queryByText(REPLACES)).toBeNull();
    expect(screen.getByText(/Processing runs again on this recording's audio/)).toBeInTheDocument();
  });

  it.each([
    ["a failed reprocess kept the transcript", { previous_publication_available: true }],
    ["lines are left from a run", { transcript: { segments: [{ start: 0, end: 1, speaker: "A", text: "Hi" }] } }],
    ["the recording cannot be read", null],
  ])("warns from the rail when %s", async (_, read) => {
    const quiet = vi.spyOn(console, "error").mockImplementation(() => {});
    if (read === null) {
      vi.mocked(getRecording).mockRejectedValue(new Error("offline"));
    } else {
      vi.mocked(getRecording).mockResolvedValue({ id: "rec-1", ...read } as unknown as Recording);
    }
    renderWithProviders(<ReprocessDialog {...props} failed />);

    await vi.waitFor(() => expect(getRecording).toHaveBeenCalledWith("rec-1"));
    await act(async () => {});
    expect(screen.getByText(REPLACES)).toBeInTheDocument();
    quiet.mockRestore();
  });

  it("has nothing to warn about from the rail when the retry keeps the lines (#1274)", async () => {
    vi.mocked(getRecording).mockResolvedValue({
      id: "rec-1",
      transcript: {
        segments: [{ start: 0, end: 1, speaker: "A", text: "Hi" }],
        text: "Hi",
        retry_keeps_lines: true,
      },
    } as unknown as Recording);
    renderWithProviders(<ReprocessDialog {...props} failed />);

    await vi.waitFor(() => expect(getRecording).toHaveBeenCalledWith("rec-1"));
    await act(async () => {});
    expect(screen.queryByText(REPLACES)).toBeNull();
    expect(screen.getByText(/Processing runs again on this recording's audio/)).toBeInTheDocument();
  });

  it("keeps the warning for a finished recording", async () => {
    renderWithProviders(<ReprocessDialog {...props} />);

    expect(await screen.findByRole("dialog", { name: "Reprocess at higher quality" })).toBeInTheDocument();
    expect(screen.getByText(REPLACES)).toBeInTheDocument();
  });

  it("sends the same request, then announces the retry for the rail and the page", async () => {
    const updated = vi.fn();
    window.addEventListener("recording-updated", updated);
    renderWithProviders(<ReprocessDialog {...props} failed />);
    await screen.findByLabelText("Language");

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    await vi.waitFor(() => expect(props.onClose).toHaveBeenCalled());
    expect(reprocessRecording).toHaveBeenCalledWith("rec-1", expect.objectContaining({
      transcription_backend: "whisper",
    }));
    expect(addNotification).toHaveBeenCalledWith({ type: "success", message: "Processing started again." });
    expect((updated.mock.calls[0][0] as CustomEvent).detail).toEqual({ id: "rec-1" });
    window.removeEventListener("recording-updated", updated);
  });
});

describe("ReprocessDialog for a finished recording", () => {
  // As the rail opens it, whose list carries no transcript.
  const props = {
    recordingId: "rec-1",
    isOpen: true,
    onClose: vi.fn(),
    currentMaxSpeakers: null,
    currentTranscriptionLanguage: null,
    failed: false,
  };
  const line = { start: 0, end: 1, speaker: "SPEAKER_00", text: "Hi" };
  const GENERAL = /the corrections and speaker names you made are lost/;
  const KEEPS = /keeps the corrections, splits and speaker names you made/;

  beforeEach(() => {
    vi.mocked(getLanguageOptions).mockResolvedValue(registry);
  });

  it("says a recording that used word settling keeps its corrections, once it knows", async () => {
    let answer: (recording: Recording) => void = () => {};
    vi.mocked(getRecording).mockReturnValue(new Promise((resolve) => { answer = resolve; }));
    renderWithProviders(<ReprocessDialog {...props} />);

    expect(await screen.findByText(GENERAL)).toBeInTheDocument();
    await act(async () => answer({
      id: "rec-1",
      transcript: { segments: [line], text: "Hi", settling_required: true },
    } as unknown as Recording));

    expect(getRecording).toHaveBeenCalledWith("rec-1");
    const warning = screen.getByText(KEEPS);
    expect(warning).toHaveTextContent("makes the transcript and speakers for this recording again");
    // The notes stay until processing writes new ones, as on any recording.
    expect(warning).toHaveTextContent(
      "The meeting notes stay until processing writes new ones, and any edits to them are lost then.",
    );
    expect(warning).not.toHaveTextContent(/cleared/);
    expect(warning).toHaveTextContent("Your own notes, tags and documents are kept.");
    expect(screen.queryByText(GENERAL)).toBeNull();
  });

  it.each([
    ["it did not use word settling", () => vi.mocked(getRecording).mockResolvedValue({
      id: "rec-1",
      transcript: { segments: [line], text: "Hi" },
    } as unknown as Recording)],
    ["it cannot be read", () => vi.mocked(getRecording).mockRejectedValue(new Error("offline"))],
  ])("gives the general warning when %s", async (_, arrange) => {
    const quiet = vi.spyOn(console, "error").mockImplementation(() => {});
    arrange();
    renderWithProviders(<ReprocessDialog {...props} />);

    await vi.waitFor(() => expect(getRecording).toHaveBeenCalledWith("rec-1"));
    await act(async () => {});
    const warning = screen.getByText(GENERAL);
    expect(warning).toHaveTextContent("replaces the current transcript and speakers");
    expect(warning).toHaveTextContent("The meeting notes stay until processing writes new ones");
    expect(warning).toHaveTextContent("Your own notes, tags and documents are kept.");
    expect(screen.queryByText(KEEPS)).toBeNull();
    quiet.mockRestore();
  });
});

describe("ReprocessDialog with the transcription endpoint", () => {
  const engine = () => screen.getByLabelText("Transcription engine") as HTMLSelectElement;
  const endpointOn = {
    transcription_endpoint_enabled: true,
    transcription_endpoint_model: "whisper-1",
  };

  it("offers no endpoint while it is off", async () => {
    await openDialog(null);
    await vi.waitFor(() => expect(getSettings).toHaveBeenCalled());

    const values = Array.from(engine().options).map((option) => option.value);
    expect(values).toEqual(["whisper", "parakeet"]);
  });

  it("opens on the endpoint while it is on, and says the audio leaves the server", async () => {
    vi.mocked(getSettings).mockResolvedValue(endpointOn);
    await openDialog("fr");

    await vi.waitFor(() => expect(engine().value).toBe("openai_compatible"));
    expect(screen.getByText(/outside this server/)).toBeInTheDocument();
    expect(screen.getByText("whisper-1")).toBeInTheDocument();
    expect(screen.queryByLabelText("Whisper Model Size")).toBeNull();

    expect(await submit()).toEqual({
      transcription_backend: "openai_compatible",
      max_speakers: null,
      transcription_language: "fr",
    });
  });

  it("names a named provider and runs its model", async () => {
    vi.mocked(getSettings).mockResolvedValue({
      ...endpointOn,
      transcription_endpoint_provider: "cloudflare",
      transcription_endpoint_cloudflare_model: "@cf/openai/whisper-large-v3-turbo",
    });
    await openDialog(null);

    await vi.waitFor(() => expect(engine().value).toBe("cloudflare"));
    expect(screen.getByText(/Cloudflare Workers AI, the transcription endpoint/)).toBeInTheDocument();
    expect(screen.getByText("@cf/openai/whisper-large-v3-turbo")).toBeInTheDocument();
    expect(await submit()).toMatchObject({ transcription_backend: "cloudflare" });
  });

  it("still lets one recording go to a local engine", async () => {
    vi.mocked(getSettings).mockResolvedValue(endpointOn);
    await openDialog(null);
    await vi.waitFor(() => expect(engine().value).toBe("openai_compatible"));

    fireEvent.change(engine(), { target: { value: "whisper" } });

    expect(screen.queryByText(/outside this server/)).toBeNull();
    expect(await submit()).toMatchObject({ transcription_backend: "whisper" });
  });
});
