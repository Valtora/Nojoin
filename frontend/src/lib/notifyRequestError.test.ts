import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { httpError } from "@/test/httpErrors";

import { useNotificationStore } from "./notificationStore";
import { notifyRequestError } from "./notifyRequestError";

describe("notifyRequestError", () => {
  beforeEach(() => {
    useNotificationStore.setState({ activeNotifications: [], history: [] });
    vi.spyOn(console, "error").mockImplementation(() => undefined);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("logs the error", () => {
    const error = httpError(404, "Tag not found");
    notifyRequestError(error, "Failed to delete tag.");

    expect(console.error).toHaveBeenCalledWith("Failed to delete tag.", error);
  });
});
