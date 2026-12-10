import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { Settings } from "@/types";
import GlossaryOutputView from "../GlossaryOutputView";
import SettingsProvider, { useSettingsContext } from "./SettingsProvider";

const api = vi.hoisted(() => ({
  getSettings: vi.fn(), updateSettings: vi.fn(), getUserMe: vi.fn(),
}));
vi.mock("@/lib/api", () => api);

let stored: Settings;

// Model the partial-update contract at the API edge, retaining omitted fields.
async function settingsRequest(value?: Settings): Promise<Settings> {
  if (value) stored = { ...stored, ...structuredClone(value) };
  return structuredClone(stored);
}

function Preference({ mode }: { mode: "immediate" | "debounced" }) {
  const { settings, loading, persistNow, updateSetting, autosave } = useSettingsContext();
  if (loading) return <p>Loading preferences</p>;
  const change = (next: Settings) => {
    if (mode === "immediate") void persistNow(next).catch(() => {});
    else updateSetting(next);
  };
  return <>
    <button onClick={() => change({ ...settings, theme: "dark" })}>Dark theme</button>
    <button onClick={() => change({ ...settings, timezone: "Europe/London" })}>London timezone</button>
    <button onClick={() => change({
      ...settings, glossary_terms: "", prefer_short_titles: false, vad_threshold: null,
      processing_tuning_install: { ...settings.processing_tuning_install },
    })}>Reset preferences</button>
    <button onClick={() => change(settings)}>Retry</button>
    <output aria-label="Save status">{autosave.status}</output>
  </>;
}

function mount(mode: "immediate" | "debounced") {
  render(<>
    <SettingsProvider><Preference mode={mode} /></SettingsProvider>
    <GlossaryOutputView notes="Kafka: event streaming" isGenerating={false} failed={false}
      canWrite busy={false} progress={null} runId={null} onCancel={async () => {}}
      onRegenerate={() => {}} onExtractMore={() => {}} />
  </>);
}

beforeEach(() => {
  vi.resetAllMocks();
  stored = { glossary_terms: "", theme: "light", timezone: "UTC" };
  api.getSettings.mockImplementation(() => settingsRequest());
  api.updateSettings.mockImplementation((value: Settings) => settingsRequest(value));
  api.getUserMe.mockResolvedValue({
    id: 1, username: "reader", role: "user", is_superuser: false, force_password_change: false,
  });
});

describe("SettingsProvider saved snapshots", () => {
  it.each(["immediate", "debounced"] as const)(
    "preserves checklist terms when a stale snapshot makes %s preference saves",
    async (mode) => {
      mount(mode);
      const dark = await screen.findByRole("button", { name: "Dark theme" });
      const kafka = screen.getByRole("checkbox", { name: "Kafka: event streaming" });
      await waitFor(() => expect(kafka).toBeEnabled());
      expect(api.getSettings).toHaveBeenCalledTimes(2);
      fireEvent.click(kafka);
      await waitFor(() => expect(kafka).toBeChecked());
      expect((await settingsRequest()).glossary_terms).toBe("Kafka: event streaming");

      fireEvent.click(dark);
      await waitFor(() => expect(api.updateSettings).toHaveBeenCalledTimes(2), { timeout: 2500 });
      await waitFor(() => expect(screen.getByLabelText("Save status")).toHaveTextContent("saved"));
      expect((await settingsRequest()).glossary_terms).toBe("Kafka: event streaming");
      expect(api.updateSettings).toHaveBeenLastCalledWith({ theme: "dark" });

      // A merged response includes Kafka, but it is not a local edit on the next save.
      fireEvent.click(screen.getByRole("button", { name: "London timezone" }));
      await waitFor(() => expect(api.updateSettings).toHaveBeenCalledTimes(3), { timeout: 2500 });
      await waitFor(() => expect(screen.getByLabelText("Save status")).toHaveTextContent("saved"));
      expect(api.updateSettings).toHaveBeenLastCalledWith({ timezone: "Europe/London" });
      const final = await settingsRequest();
      expect(final).toMatchObject({
        glossary_terms: "Kafka: event streaming", theme: "dark", timezone: "Europe/London",
      });
    },
  );

  it("keeps a failed change pending for an explicit retry", async () => {
    mount("immediate");
    const dark = await screen.findByRole("button", { name: "Dark theme" });
    api.updateSettings.mockRejectedValueOnce(new Error("Temporary save failure"));
    fireEvent.click(dark);
    await waitFor(() => expect(screen.getByLabelText("Save status")).toHaveTextContent("error"));
    expect((await settingsRequest()).theme).toBe("light");
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(screen.getByLabelText("Save status")).toHaveTextContent("saved"));
    expect(api.updateSettings).toHaveBeenLastCalledWith({ theme: "dark" });
    expect((await settingsRequest()).theme).toBe("dark");
  });

  it("saves empty, false and null changes without resending an equal nested value", async () => {
    await settingsRequest({
      glossary_terms: "Own: definition", prefer_short_titles: true, vad_threshold: 0.5,
      processing_tuning_install: { phantom_embedding_floor: null, phantom_merge_threshold: null },
    });
    mount("immediate");
    fireEvent.click(await screen.findByRole("button", { name: "Reset preferences" }));
    await waitFor(() => expect(screen.getByLabelText("Save status")).toHaveTextContent("saved"));
    expect(api.updateSettings).toHaveBeenCalledExactlyOnceWith({
      glossary_terms: "", prefer_short_titles: false, vad_threshold: null,
    });
    expect(await settingsRequest()).toMatchObject({
      glossary_terms: "", prefer_short_titles: false, vad_threshold: null,
    });
  });
});
