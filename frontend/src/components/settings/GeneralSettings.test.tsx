import { describe, expect, it, vi } from "vitest";

import { fireEvent, renderWithProviders, screen } from "@/test/renderWithProviders";
import type { Settings } from "@/types";

import GeneralSettings from "./GeneralSettings";

function renderProcessing(settings: Settings) {
  const onUpdate = vi.fn();
  renderWithProviders(
    <GeneralSettings settings={settings} onUpdate={onUpdate} sections={["processing"]} />,
  );
  return onUpdate;
}

describe("GeneralSettings processing: no muting switches (#961, #1211)", () => {
  it("offers no switch for muting before transcription or speaker separation", () => {
    renderProcessing({});

    expect(screen.queryByRole("switch", { name: /transcription/i })).not.toBeInTheDocument();
    expect(screen.queryByText(/Mute non-speech/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Faster speaker separation/)).not.toBeInTheDocument();
    expect(screen.getAllByRole("switch").map((s) => s.getAttribute("aria-labelledby"))).toEqual([
      "recording-vad-label",
      "recording-remeasure-delivery-label",
      "recording-diarization-label",
    ]);
  });

  it("still saves voice activity detection and speaker separation", () => {
    const onUpdate = renderProcessing({ enable_vad: true, enable_diarization: true });

    fireEvent.click(screen.getByRole("switch", { name: "Voice activity detection" }));
    expect(onUpdate).toHaveBeenLastCalledWith(expect.objectContaining({ enable_vad: false }));

    fireEvent.click(screen.getByRole("switch", { name: "Speaker separation" }));
    expect(onUpdate).toHaveBeenLastCalledWith(
      expect.objectContaining({ enable_diarization: false }),
    );
  });
});
