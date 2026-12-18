import type { AxiosAdapter, AxiosResponse } from "axios";
import { afterEach, describe, expect, it, vi } from "vitest";

import { useSessionStore, resetSessionForTests } from "@/lib/session";

import api from "./client";
import { getUpdateNotice } from "./version";

const originalAdapter = api.defaults.adapter;

/** Answers as the server does, with axios's own say on what counts as a failure. */
const answerWith = (status: number, data: unknown) => {
  const adapter: AxiosAdapter = async (config) => {
    const response = { data, status, statusText: "", headers: {}, config } as AxiosResponse;
    if (config.validateStatus?.(status)) return response;
    throw Object.assign(new Error(`status ${status}`), { config, response, isAxiosError: true });
  };
  api.defaults.adapter = adapter;
};

describe("getUpdateNotice", () => {
  afterEach(() => {
    api.defaults.adapter = originalAdapter;
    resetSessionForTests();
    vi.restoreAllMocks();
  });

  it("returns the server's answer", async () => {
    const notice = { is_update_available: false, current_version: "9.1.0" };
    answerWith(200, notice);
    await expect(getUpdateNotice()).resolves.toEqual(notice);
  });

  // The check runs by itself on a page left open, where somebody may have
  // typed something: an ended session must not take the page to /login.
  it.each([
    [401, "Not authenticated"],
    [403, "Password change required"],
  ])("rejects a refused session (%i) and leaves the page where it is", async (status, detail) => {
    answerWith(status, { detail });
    const before = window.location.href;

    await expect(getUpdateNotice()).rejects.toThrow();

    expect(window.location.href).toBe(before);
    expect(useSessionStore.getState().signInRequired).toBe(false);
  });

  it("rejects when the server fails", async () => {
    answerWith(502, "Bad gateway");
    await expect(getUpdateNotice()).rejects.toThrow("status 502");
  });
});
