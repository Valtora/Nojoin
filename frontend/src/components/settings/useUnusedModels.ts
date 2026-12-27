"use client";

import { useCallback, useEffect, useRef, useState } from "react";

import type { UnusedModel } from "@/types";
import { deleteUnusedModel, getUnusedModels } from "@/lib/api";
import { getErrorMessage } from "@/lib/errors";
import { useNotificationStore } from "@/lib/notificationStore";
import { formatMegabytes } from "./modelSize";

interface UseUnusedModelsOptions {
  isAdmin: boolean;
  /** While a model is being prepared or deleted. The list is read again after it. */
  busy: boolean;
  /** Reads the main list again: it shows some of the same models. */
  refreshStatus: () => Promise<unknown>;
}

export interface UnusedModels {
  unusedModels: UnusedModel[];
  deletingUnused: string | null;
  deleteUnused: (model: UnusedModel) => Promise<void>;
}

/**
 * The speech models on disk that nothing loads. Read when the page opens and
 * after something changed them, never on a timer: the server reads the size
 * of each file.
 */
export function useUnusedModels({
  isAdmin,
  busy,
  refreshStatus,
}: UseUnusedModelsOptions): UnusedModels {
  const { addNotification } = useNotificationStore();
  const [unusedModels, setUnusedModels] = useState<UnusedModel[]>([]);
  const [deletingUnused, setDeletingUnused] = useState<string | null>(null);
  const latestRead = useRef(0);

  const refresh = useCallback((): Promise<void> => {
    const read = ++latestRead.current;
    return getUnusedModels().then((models) => {
      if (read === latestRead.current) setUnusedModels(models);
    }).catch((error: unknown) => {
      console.error("Failed to read the unused models", error);
    });
  }, []);

  useEffect(() => {
    if (isAdmin && !busy) void refresh();
  }, [isAdmin, busy, refresh]);

  const deleteUnused = async (model: UnusedModel) => {
    setDeletingUnused(model.id);
    try {
      await deleteUnusedModel(model.id);
      addNotification({
        type: "success",
        message: `${model.label} deleted, freeing ${formatMegabytes(model.size_bytes)}.`,
      });
    } catch (error: unknown) {
      addNotification({
        type: "error",
        message: `Could not delete ${model.label}: ${getErrorMessage(error, "Unknown error")}`,
      });
    }
    // After a refusal too: a model that came into use leaves the list.
    await Promise.all([refresh(), refreshStatus()]);
    setDeletingUnused(null);
  };

  return { unusedModels, deletingUnused, deleteUnused };
}
