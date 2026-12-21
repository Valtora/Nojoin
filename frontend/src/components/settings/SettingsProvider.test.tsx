import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { UserRole, type Settings } from "@/types";

import SettingsProvider, { useSettingsContext } from "./SettingsProvider";

const api = vi.hoisted(() => ({
  getUserMe: vi.fn(),
  getSettings: vi.fn(),
  updateSettings: vi.fn(),
}));
vi.mock("@/lib/api", () => api);

/**
 * The server as POST /settings treats a body: each key it carries replaces the
 * stored value, and a key it leaves out keeps whatever is stored.
 */
let stored: Settings;

const read = (): Settings => structuredClone(stored);
const write = async (body: Settings): Promise<Settings> => {
  stored = { ...stored, ...structuredClone(body) };
  return read();
};

/** A change made somewhere other than this page: another tab or account. */
const changeElsewhere = (change: Settings) => {
  stored = { ...stored, ...change };
};

const LOADED: Settings = {
  theme: "light",
  timezone: "UTC",
  glossary_terms: "Kafka: event streaming",
  install_glossary_terms: "",
  meeting_edge_context_level: 3,
  prefer_short_titles: true,
  vad_threshold: 0.4,
  processing_tuning_install: {
    phantom_embedding_floor: null,
    phantom_merge_threshold: null,
  },
};

type Mode = "persistNow" | "updateSetting";

function Page({ mode }: { mode: Mode }) {
  const { settings, loading, persistNow, updateSetting, autosave } =
    useSettingsContext();
  if (loading) {
    return <p>Loading</p>;
  }
  const change = (next: Settings) => {
    if (mode === "persistNow") {
      persistNow(next).catch(() => {});
    } else {
      updateSetting(next);
    }
  };
  return (
    <>
      <button onClick={() => change({ ...settings, theme: "dark" })}>Dark</button>
      <button onClick={() => change({ ...settings, timezone: "Europe/London" })}>
        London
      </button>
      <button
        onClick={() =>
          change({
            ...settings,
            glossary_terms: "",
            prefer_short_titles: false,
            vad_threshold: null,
            processing_tuning_install: { ...settings.processing_tuning_install },
          })
        }
      >
        Clear
      </button>
      <output aria-label="Save status">{autosave.status}</output>
    </>
  );
}

async function openPage(mode: Mode = "persistNow") {
  render(
    <SettingsProvider>
      <Page mode={mode} />
    </SettingsProvider>,
  );
  await screen.findByRole("button", { name: "Dark" });
}

const saved = () =>
  waitFor(() => expect(screen.getByLabelText("Save status")).toHaveTextContent("saved"), {
    timeout: 2500,
  });

beforeEach(() => {
  vi.resetAllMocks();
  stored = structuredClone(LOADED);
  api.getUserMe.mockResolvedValue({
    id: 1,
    username: "alice",
    role: UserRole.ADMIN,
    is_superuser: false,
    force_password_change: false,
  });
  api.getSettings.mockImplementation(async () => read());
  api.updateSettings.mockImplementation(write);
});

describe("SettingsProvider saves", () => {
  it.each<Mode>(["persistNow", "updateSetting"])(
    "a change saved with %s leaves settings changed elsewhere since the page loaded",
    async (mode) => {
      await openPage(mode);
      // Another tab edits the glossary, another administrator the shared one,
      // and a recording page the Meeting Edge level.
      changeElsewhere({
        glossary_terms: "Kafka: event streaming\nFlink: stream processing",
        install_glossary_terms: "Acme: the client",
        meeting_edge_context_level: 5,
      });

      fireEvent.click(screen.getByRole("button", { name: "Dark" }));
      await waitFor(() => expect(api.updateSettings).toHaveBeenCalledTimes(1), {
        timeout: 2500,
      });
      await saved();

      expect(api.updateSettings).toHaveBeenCalledWith({ theme: "dark" });
      expect(stored).toMatchObject({
        theme: "dark",
        glossary_terms: "Kafka: event streaming\nFlink: stream processing",
        install_glossary_terms: "Acme: the client",
        meeting_edge_context_level: 5,
      });
    },
  );

  it("sends only what changed since the last save", async () => {
    await openPage();

    fireEvent.click(screen.getByRole("button", { name: "Dark" }));
    await waitFor(() => expect(api.updateSettings).toHaveBeenCalledTimes(1));
    await saved();
    fireEvent.click(screen.getByRole("button", { name: "London" }));
    await waitFor(() => expect(api.updateSettings).toHaveBeenCalledTimes(2));

    expect(api.updateSettings).toHaveBeenLastCalledWith({ timezone: "Europe/London" });
  });

  it("sends a change again with the next one when its save failed", async () => {
    api.updateSettings.mockRejectedValueOnce(new Error("Network Error"));
    await openPage();

    fireEvent.click(screen.getByRole("button", { name: "Dark" }));
    await waitFor(() =>
      expect(screen.getByLabelText("Save status")).toHaveTextContent("error"),
    );
    expect(stored.theme).toBe("light");
    fireEvent.click(screen.getByRole("button", { name: "London" }));
    await saved();

    expect(api.updateSettings).toHaveBeenLastCalledWith({
      theme: "dark",
      timezone: "Europe/London",
    });
    expect(stored).toMatchObject({ theme: "dark", timezone: "Europe/London" });
  });

  it("sends a change made during a save in the save after it, alone", async () => {
    let finish: () => void = () => {};
    api.updateSettings.mockImplementationOnce(
      (body: Settings) =>
        new Promise<Settings>((resolve) => {
          finish = () => resolve(write(body));
        }),
    );
    await openPage();

    fireEvent.click(screen.getByRole("button", { name: "Dark" }));
    await waitFor(() => expect(api.updateSettings).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole("button", { name: "London" }));
    await act(async () => finish());
    await waitFor(() => expect(api.updateSettings).toHaveBeenCalledTimes(2));
    await saved();

    expect(api.updateSettings).toHaveBeenNthCalledWith(1, { theme: "dark" });
    expect(api.updateSettings).toHaveBeenNthCalledWith(2, {
      timezone: "Europe/London",
    });
  });

  it("makes an immediate save once, though the debounce passes after it", async () => {
    await openPage();

    fireEvent.click(screen.getByRole("button", { name: "Dark" }));
    await saved();
    await act(() => new Promise((resolve) => setTimeout(resolve, 1500)));

    expect(api.updateSettings).toHaveBeenCalledTimes(1);
  });

  it("sends empty, false and null values, and no unchanged nested value", async () => {
    await openPage();

    fireEvent.click(screen.getByRole("button", { name: "Clear" }));
    await saved();

    expect(api.updateSettings).toHaveBeenCalledExactlyOnceWith({
      glossary_terms: "",
      prefer_short_titles: false,
      vad_threshold: null,
    });
  });
});
