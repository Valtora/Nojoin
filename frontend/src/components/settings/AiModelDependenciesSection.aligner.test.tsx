import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";

import type { ModelStatusInfo, SystemModelStatus } from "@/types";
import AiModelDependenciesSection from "./AiModelDependenciesSection";

function renderAligner(
  status: Partial<ModelStatusInfo> = {}, isAdmin = true, preparationRunning = false,
) {
  const startPreparation = vi.fn().mockResolvedValue(true);
  const handleDeleteModel = vi.fn();
  const ready: ModelStatusInfo = { downloaded: true, path: "/cache/model", checked_paths: [] };
  const modelStatus: SystemModelStatus = {
    whisper: ready, pyannote: ready, embedding: ready,
    parakeet: ready, segmentation: ready, nemotron: ready,
    forced_aligner: {
      downloaded: false, path: null, checked_paths: [], state: "absent",
      size_bytes: 1_839_000_000, ...status,
    },
  };
  render(
    <AiModelDependenciesSection
      modelStatus={modelStatus}
      deleting={null}
      handleDeleteModel={handleDeleteModel}
      isAdmin={isAdmin}
      downloadProgress={null}
      preparationRunning={preparationRunning}
      startPreparation={startPreparation}
      unused={{ unusedModels: [], deletingUnused: null, deleteUnused: vi.fn() }}
    />,
  );
  const row = within(screen.getByText("Word timing aligner").closest(".settings-cell") as HTMLElement);
  return { row, startPreparation, handleDeleteModel };
}

describe("Forced aligner model downloads", () => {
  it("does not offer Retry now while another preparation keeps it disabled (#971)", () => {
    const { row, startPreparation } = renderAligner({ state: "retry_wait" }, true, true);
    const retry = row.getByRole("button", { name: "Retry" }) as HTMLButtonElement;
    expect(retry.disabled).toBe(true);
    expect(row.queryByText(/Retry starts now/)).toBeNull();
    expect(row.getByText(/Retry is available once the running preparation finishes/)).toBeTruthy();
    fireEvent.click(retry);
    expect(startPreparation).not.toHaveBeenCalled();
  });

  it("deletes the verified aligner's managed cache", () => {
    const { row, handleDeleteModel } = renderAligner({ state: "ready", downloaded: true });
    fireEvent.click(row.getByRole("button", { name: "Delete Word timing aligner" }));
    expect(handleDeleteModel).toHaveBeenCalledExactlyOnceWith("forced_aligner");
  });

  it("prevents a non-admin download", () => {
    const { row, startPreparation } = renderAligner({}, false);
    const download = row.getByRole("button", { name: "Download" }) as HTMLButtonElement;
    expect(download.disabled).toBe(true);
    fireEvent.click(download);
    expect(startPreparation).not.toHaveBeenCalled();
  });
});
