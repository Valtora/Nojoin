import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { SystemModelStatus, UnusedModel } from "@/types";
import AiModelDependenciesSection from "./AiModelDependenciesSection";
import { useUnusedModels } from "./useUnusedModels";

const mocks = vi.hoisted(() => ({
  getUnusedModels: vi.fn(),
  deleteUnusedModel: vi.fn(),
  addNotification: vi.fn(),
  refreshStatus: vi.fn(),
}));
vi.mock("@/lib/api", () => mocks);
vi.mock("@/lib/notificationStore", () => ({
  useNotificationStore: () => ({ addNotification: mocks.addNotification }),
}));

const CANARY: UnusedModel = {
  id: "canary", label: "Canary", reason: "retired",
  size_bytes: 4_757_000_041, download_bytes: null, status_key: null,
};
const INT8: UnusedModel = {
  id: "parakeet-int8", label: "Parakeet int8 files", reason: "precision",
  size_bytes: 640_000_000, download_bytes: null, status_key: null,
};
const WHISPER: UnusedModel = {
  id: "whisper-turbo", label: "Whisper turbo", reason: "engine",
  size_bytes: 1_617_941_637, download_bytes: 1_617_941_637, status_key: "whisper",
};
const model = (downloaded: boolean) => ({ downloaded, path: null, checked_paths: [] });
const status = (whisper = true): SystemModelStatus => ({
  whisper: model(whisper), parakeet: model(true), pyannote: model(true),
  embedding: model(true), segmentation: model(true),
});

function Page({ isAdmin = true, preparing = false, whisper = true }) {
  const unused = useUnusedModels({ isAdmin, busy: preparing, refreshStatus: mocks.refreshStatus });
  return (
    <AiModelDependenciesSection
      modelStatus={status(whisper)} deleting={null} handleDeleteModel={vi.fn()} isAdmin={isAdmin}
      downloadProgress={null} preparationRunning={preparing} startPreparation={vi.fn()} unused={unused}
    />
  );
}

const open = async (props = {}) => {
  const view = render(<Page {...props} />);
  await act(async () => {});
  return view;
};
const deleteButton = (label: string) =>
  screen.getByRole<HTMLButtonElement>("button", { name: `Delete ${label}` });

describe("unused models", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.getUnusedModels.mockResolvedValue([CANARY, INT8, WHISPER]);
    mocks.deleteUnusedModel.mockResolvedValue(undefined);
    mocks.refreshStatus.mockResolvedValue(null);
  });

  it("lists each with its size and why nothing loads it", async () => {
    await open();

    expect(screen.getAllByText("Unused")).toHaveLength(3);
    expect(screen.getByText("On disk: 4757 MB.")).toBeTruthy();
    expect(screen.getAllByText(/nothing can load (it|them) any more/)).toHaveLength(2);
    expect(
      screen.getByText("Transcription uses another engine. Choosing it again downloads 1618 MB."),
    ).toBeTruthy();
  });

  it("shows a model once, by its unused row while it is on disk", async () => {
    const { rerender } = await open();
    expect(screen.queryByText("Whisper")).toBeNull();

    rerender(<Page whisper={false} />);

    // Not whole on disk: its own row still offers the download.
    expect(screen.getByText("Whisper")).toBeTruthy();
  });

  it("deletes one only once confirmed, then reads both lists again", async () => {
    await open();
    mocks.getUnusedModels.mockResolvedValue([INT8, WHISPER]);

    fireEvent.click(deleteButton("Canary"));
    fireEvent.click(await screen.findByRole("button", { name: "Cancel" }));
    expect(mocks.deleteUnusedModel).not.toHaveBeenCalled();
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    fireEvent.click(deleteButton("Canary"));
    const dialog = await screen.findByRole("dialog");
    expect(dialog.textContent).toContain("This frees 4757 MB on the server.");
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));

    await waitFor(() => expect(screen.queryByText("Canary")).toBeNull());
    expect(mocks.deleteUnusedModel).toHaveBeenCalledExactlyOnceWith("canary");
    expect(mocks.refreshStatus).toHaveBeenCalledOnce();
    expect(mocks.addNotification).toHaveBeenCalledWith({
      type: "success", message: "Canary deleted, freeing 4757 MB.",
    });
  });

  it.each([
    ["Canary", [INT8, WHISPER], "Delete Parakeet int8 files"],
    ["Parakeet int8 files", [CANARY, WHISPER], "Delete Whisper turbo"],
    ["Whisper turbo", [CANARY, INT8], "Delete Parakeet int8 files"],
  ])("moves focus on once %s is gone", async (label, left, next) => {
    let finish = () => {};
    mocks.deleteUnusedModel.mockReturnValue(new Promise<void>((resolve) => { finish = resolve; }));
    await open();
    deleteButton(label).focus();
    fireEvent.click(deleteButton(label));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    // Its own button waits with it. The others are disabled.
    await waitFor(() => expect(document.activeElement).toBe(deleteButton(label)));

    mocks.getUnusedModels.mockResolvedValue(left);
    await act(async () => finish());

    await waitFor(() => expect(document.activeElement?.getAttribute("aria-label")).toBe(next));
  });

  it("deletes once for a double click", async () => {
    await open();
    fireEvent.click(deleteButton("Canary"));
    const dialog = await screen.findByRole("dialog");
    const confirm = within(dialog).getByRole("button", { name: "Delete" });

    // Both land before the dialog has gone.
    await act(async () => { confirm.click(); confirm.click(); });

    expect(mocks.deleteUnusedModel).toHaveBeenCalledOnce();
  });

  it("gives the server's reason for a refusal and drops a model now in use", async () => {
    await open();
    mocks.deleteUnusedModel.mockRejectedValue({
      response: { status: 409, data: { detail: "Transcription uses this model now." } },
    });
    mocks.getUnusedModels.mockResolvedValue([CANARY]);

    fireEvent.click(deleteButton("Whisper turbo"));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));

    await waitFor(() => expect(screen.queryByText("Whisper turbo")).toBeNull());
    expect(mocks.addNotification).toHaveBeenCalledWith({
      type: "error",
      message: "Could not delete Whisper turbo: Transcription uses this model now.",
    });
  });

  it("holds Delete while models are prepared, and reads the list once after", async () => {
    const { rerender } = await open();
    rerender(<Page preparing />);
    expect(deleteButton("Canary").disabled).toBe(true);
    expect(mocks.getUnusedModels).toHaveBeenCalledTimes(1);

    rerender(<Page />);
    await act(async () => {});

    expect(deleteButton("Canary").disabled).toBe(false);
    expect(mocks.getUnusedModels).toHaveBeenCalledTimes(2);
  });

  it("asks nothing for a member", async () => {
    await open({ isAdmin: false });

    expect(mocks.getUnusedModels).not.toHaveBeenCalled();
    expect(screen.queryByText("Unused")).toBeNull();
  });
});
