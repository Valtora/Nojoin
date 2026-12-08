import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { Settings } from "@/types";

const mocks = vi.hoisted(() => ({
  checkTranscriptionEndpoint: vi.fn(),
  addNotification: vi.fn(),
}));
vi.mock("@/lib/api", () => ({
  checkTranscriptionEndpoint: mocks.checkTranscriptionEndpoint,
}));
vi.mock("@/lib/notificationStore", () => ({
  useNotificationStore: () => ({ addNotification: mocks.addNotification }),
}));

import TranscriptionEndpointSection from "./TranscriptionEndpointSection";

const SAVED: Settings = {
  transcription_backend: "whisper",
  transcription_endpoint_enabled: true,
  transcription_endpoint_url: "http://stt.example.test/v1",
  transcription_endpoint_model: "whisper-1",
  transcription_endpoint_api_key: "sk-...wxyz",
};

const renderSection = (settings: Settings = {}) => {
  const onPersist = vi.fn().mockResolvedValue(undefined);
  const onRevert = vi.fn();
  const view = render(
    <TranscriptionEndpointSection
      settings={settings}
      onPersist={onPersist}
      onRevert={onRevert}
    />,
  );
  return { ...view, onPersist, onRevert };
};

const button = (name: string) =>
  screen.getByRole("button", { name }) as HTMLButtonElement;
const type = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
const finalSwitch = () =>
  screen.getByRole("switch", { name: "Send final transcripts to the endpoint" });
const liveSwitch = () =>
  screen.getByRole("switch", { name: "Send live captions to the endpoint" });

beforeEach(() => {
  vi.clearAllMocks();
});

describe("TranscriptionEndpointSection", () => {
  it("says plainly that meeting audio leaves the server", () => {
    renderSection();

    expect(screen.getByText("Meeting audio leaves this server")).toBeTruthy();
    expect(screen.getByText("Off")).toBeTruthy();
    expect(screen.getByText("Not set")).toBeTruthy();
  });

  it("shows the key only masked, as the server sends it", () => {
    renderSection(SAVED);

    expect(screen.getByText("On")).toBeTruthy();
    expect(screen.getByText("Set (sk-...wxyz)")).toBeTruthy();
  });

  it("will not turn on without an address and a model", () => {
    renderSection();

    fireEvent.click(finalSwitch());

    expect(screen.getByText("Add an address and a model to turn the endpoint on.")).toBeTruthy();
    expect(button("Save").disabled).toBe(true);
  });

  it("saves the address as the server stores it, on Save only", async () => {
    const { onPersist } = renderSection({ transcription_backend: "whisper" });

    type("Address", "  http://stt.example.test/v1/ ");
    type("Model", " whisper-1 ");
    fireEvent.click(finalSwitch());
    expect(onPersist).not.toHaveBeenCalled();
    expect(screen.getByText("Unsaved changes")).toBeTruthy();
    fireEvent.click(button("Save"));

    await waitFor(() => expect(onPersist).toHaveBeenCalledTimes(1));
    expect(onPersist).toHaveBeenCalledWith({
      transcription_backend: "whisper",
      transcription_endpoint_enabled: true,
      transcription_endpoint_live_enabled: false,
      transcription_endpoint_provider: "openai_compatible",
      transcription_endpoint_url: "http://stt.example.test/v1",
      transcription_endpoint_model: "whisper-1",
      transcription_endpoint_ovh_model: "",
      transcription_endpoint_cloudflare_account_id: "",
      transcription_endpoint_cloudflare_model: "",
    });
    await waitFor(() =>
      expect(mocks.addNotification).toHaveBeenCalledWith({
        type: "success",
        message: "Transcription endpoint saved.",
      }),
    );
  });

  it("puts the saved settings back and says why when the server refuses", async () => {
    const { onPersist, onRevert } = renderSection(SAVED);
    onPersist.mockRejectedValue({
      response: { data: { detail: "The transcription endpoint address cannot be loopback." } },
    });

    type("Address", "http://127.0.0.1:8000/v1");
    fireEvent.click(button("Save"));

    await waitFor(() => expect(onRevert).toHaveBeenCalledWith(SAVED));
    expect(mocks.addNotification).toHaveBeenCalledWith({
      type: "error",
      message: "The transcription endpoint address cannot be loopback.",
    });
  });

  it("tests only the saved values", () => {
    renderSection(SAVED);
    expect(button("Test connection").disabled).toBe(false);

    type("Model", "whisper-2");

    expect(button("Test connection").disabled).toBe(true);
  });

  it("cannot test while a save is still on its way to the server", async () => {
    let finish = () => {};
    const onPersist = vi.fn(
      () => new Promise<void>((resolve) => {
        finish = resolve;
      }),
    );
    const onRevert = vi.fn();
    const { rerender } = render(
      <TranscriptionEndpointSection settings={SAVED} onPersist={onPersist} onRevert={onRevert} />,
    );

    type("Model", "whisper-2");
    fireEvent.click(button("Save"));
    // The page takes the new values before the server answers.
    const next = { ...SAVED, transcription_endpoint_model: "whisper-2" };
    rerender(
      <TranscriptionEndpointSection settings={next} onPersist={onPersist} onRevert={onRevert} />,
    );
    expect(button("Test connection").disabled).toBe(true);

    finish();
    await waitFor(() => expect(button("Test connection").disabled).toBe(false));
  });

  it("cannot test before an address and a model are saved", () => {
    renderSection();

    expect(button("Test connection").disabled).toBe(true);
  });

  it("shows what the test found", async () => {
    mocks.checkTranscriptionEndpoint.mockResolvedValue({
      ok: true,
      message: "The endpoint answered with word timings.",
      word_timestamps: true,
    });
    renderSection(SAVED);

    fireEvent.click(button("Test connection"));

    expect((await screen.findByRole("status")).textContent).toContain(
      "The endpoint answered with word timings.",
    );
  });

  it("shows why a test could not run", async () => {
    mocks.checkTranscriptionEndpoint.mockRejectedValue(new Error("Network Error"));
    renderSection(SAVED);

    fireEvent.click(button("Test connection"));

    expect((await screen.findByRole("status")).textContent).toContain("Network Error");
  });

  it("saves Cloudflare's account ID and model and names its token's variable", async () => {
    const { onPersist } = renderSection({
      transcription_endpoint_cloudflare_model: "@cf/openai/whisper-large-v3-turbo",
      cf_workers_ai_token: "cf-...abcd",
    });

    fireEvent.change(screen.getByLabelText("Provider"), {
      target: { value: "cloudflare" },
    });
    expect(screen.queryByLabelText("Address")).toBeNull();
    expect(screen.getByText(/CF_WORKERS_AI_TOKEN/)).toBeTruthy();
    expect(screen.getByText("Set (cf-...abcd)")).toBeTruthy();

    fireEvent.click(finalSwitch());
    expect(
      screen.getByText("Add the account ID and a model to turn the endpoint on."),
    ).toBeTruthy();
    type("Account ID", " 0123456789ABCDEF0123456789ABCDEF ");
    fireEvent.click(button("Save"));

    await waitFor(() => expect(onPersist).toHaveBeenCalledTimes(1));
    expect(onPersist).toHaveBeenCalledWith(
      expect.objectContaining({
        transcription_endpoint_enabled: true,
        transcription_endpoint_provider: "cloudflare",
        transcription_endpoint_cloudflare_account_id: "0123456789abcdef0123456789abcdef",
        transcription_endpoint_cloudflare_model: "@cf/openai/whisper-large-v3-turbo",
      }),
    );
  });

  it("asks OVHcloud only for a model and names its token's variable", () => {
    renderSection({ transcription_endpoint_provider: "ovh" });

    expect(screen.queryByLabelText("Address")).toBeNull();
    expect(screen.getByText(/OVH_AI_ENDPOINTS_TOKEN/)).toBeTruthy();
    expect(screen.getByText("Not set")).toBeTruthy();

    fireEvent.click(finalSwitch());

    expect(screen.getByText("Add a model to turn the endpoint on.")).toBeTruthy();
    expect(button("Save").disabled).toBe(true);
  });

  it.each([
    ["Account ID", "0123-not-an-id", "The account ID is 32 characters of 0-9 and a-f."],
    ["Model", "whisper-large-v3-turbo", "The model is a Workers AI model ID starting with @cf/."],
  ])(
    "keeps a Cloudflare %s the server would refuse from Save, and keeps what was typed",
    (label, value, reason) => {
      const { onPersist } = renderSection({
        transcription_endpoint_provider: "cloudflare",
        transcription_endpoint_cloudflare_account_id: "0123456789abcdef0123456789abcdef",
        transcription_endpoint_cloudflare_model: "@cf/openai/whisper-large-v3-turbo",
      });

      type(label, value);

      expect(screen.getByText(reason)).toBeTruthy();
      expect(button("Save").disabled).toBe(true);
      fireEvent.click(button("Save"));
      expect(onPersist).not.toHaveBeenCalled();
      expect((screen.getByLabelText(label) as HTMLInputElement).value).toBe(value);

      // Under another provider the field is hidden but still sent, so the
      // reason names Cloudflare.
      fireEvent.change(screen.getByLabelText("Provider"), { target: { value: "ovh" } });
      expect(screen.getByText(reason.replace("The ", "The Cloudflare "))).toBeTruthy();
      expect(button("Save").disabled).toBe(true);
    },
  );

  it("drops the last test's result when the provider changes", async () => {
    mocks.checkTranscriptionEndpoint.mockResolvedValue({
      ok: true,
      message: "The endpoint answered with word timings.",
      word_timestamps: true,
    });
    renderSection(SAVED);
    fireEvent.click(button("Test connection"));
    await screen.findByRole("status");

    fireEvent.change(screen.getByLabelText("Provider"), {
      target: { value: "cloudflare" },
    });

    expect(screen.queryByRole("status")).toBeNull();
  });

  it.each([
    ["ovh", {}, "OVH_AI_ENDPOINTS_TOKEN is not set"],
    ["cloudflare", {}, "CF_WORKERS_AI_TOKEN is not set"],
    ["cloudflare", { cf_workers_ai_token: "cf-...abcd" }, null],
    ["openai_compatible", {}, null],
  ] as const)(
    "warns while %s is on without its token: %j",
    (provider, keys, warning) => {
      renderSection({ transcription_endpoint_provider: provider, ...keys });
      expect(screen.queryByRole("alert")).toBeNull();

      fireEvent.click(finalSwitch());

      const alert = screen.queryByRole("alert");
      if (warning) {
        expect(alert?.textContent).toContain(warning);
        expect(alert?.textContent).toContain("every final transcript would fail");
      } else {
        expect(alert).toBeNull();
      }
    },
  );

  it("saves live captions on their own switch", async () => {
    const { onPersist } = renderSection({
      ...SAVED,
      transcription_endpoint_enabled: false,
    });
    expect(screen.getByText("Off")).toBeTruthy();

    fireEvent.click(liveSwitch());
    fireEvent.click(button("Save"));

    await waitFor(() => expect(onPersist).toHaveBeenCalledTimes(1));
    expect(onPersist).toHaveBeenCalledWith(
      expect.objectContaining({
        transcription_endpoint_enabled: false,
        transcription_endpoint_live_enabled: true,
      }),
    );
  });

  it("shows the endpoint on while only live captions use it", () => {
    renderSection({
      ...SAVED,
      transcription_endpoint_enabled: false,
      transcription_endpoint_live_enabled: true,
    });

    expect(screen.getByText("On")).toBeTruthy();
    expect((finalSwitch() as HTMLButtonElement).getAttribute("aria-checked")).toBe("false");
    expect((liveSwitch() as HTMLButtonElement).getAttribute("aria-checked")).toBe("true");
  });

  it("will not send live captions without the provider's settings", () => {
    renderSection();

    fireEvent.click(liveSwitch());

    expect(screen.getByText("Add an address and a model to turn the endpoint on.")).toBeTruthy();
    expect(button("Save").disabled).toBe(true);
  });

  it("warns that live captions alone could not use the endpoint without its token", () => {
    renderSection({ transcription_endpoint_provider: "ovh" });

    fireEvent.click(liveSwitch());

    const alert = screen.getByRole("alert");
    expect(alert.textContent).toContain("OVH_AI_ENDPOINTS_TOKEN is not set");
    expect(alert.textContent).toContain("live captions could not use the endpoint");
  });

  it("follows the saved values when they change and drops a stale result", async () => {
    mocks.checkTranscriptionEndpoint.mockResolvedValue({
      ok: false,
      message: "Could not reach the endpoint.",
      word_timestamps: null,
    });
    const { rerender, onPersist, onRevert } = renderSection(SAVED);
    fireEvent.click(button("Test connection"));
    await screen.findByRole("status");

    rerender(
      <TranscriptionEndpointSection
        settings={{ ...SAVED, transcription_endpoint_model: "whisper-large" }}
        onPersist={onPersist}
        onRevert={onRevert}
      />,
    );

    expect((screen.getByLabelText("Model") as HTMLInputElement).value).toBe("whisper-large");
    expect(screen.queryByRole("status")).toBeNull();
  });
});
