import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";

import type { ConnectedApp } from "@/lib/api";

const mocks = vi.hoisted(() => ({ getConnectedApps: vi.fn() }));

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  getConnectedApps: mocks.getConnectedApps,
  // Refused rather than sent over the network. The user's time zone falls
  // back to the browser's, as it did when the real request failed (#1023).
  getSettings: () => Promise.reject(new Error("No settings in this test.")),
}));

import ConnectedAppsSettings from "./ConnectedAppsSettings";

function app(overrides: Partial<ConnectedApp>): ConnectedApp {
  return {
    grant_id: "grant",
    client_name: "Claude",
    redirect_kind: "verified",
    verified_app: "claude",
    redirect_host: "claude.ai",
    scope: "mcp:read mcp:write",
    created_at: "not-a-timestamp",
    last_used_at: null,
    ...overrides,
  };
}

describe("ConnectedAppsSettings", () => {
  it("names only a verified app, and gives any other's name as its own", async () => {
    mocks.getConnectedApps.mockResolvedValue([
      app({ grant_id: "claude" }),
      app({ grant_id: "codex", client_name: "Codex", redirect_kind: "local", verified_app: null, redirect_host: "127.0.0.1" }),
      app({ grant_id: "other", redirect_kind: "unverified", verified_app: null, redirect_host: "connector.example.net" }),
    ]);
    render(<ConnectedAppsSettings />);

    expect(await screen.findByText("Claude")).toBeTruthy();
    expect(
      screen.getByText("Read · Write · Connected not-a-timestamp · Last used Never"),
    ).toBeTruthy();
    expect(screen.getByText("App on this computer")).toBeTruthy();
    expect(
      screen.getByText("Gave its name as “Codex” · Read · Write · Connected not-a-timestamp · Last used Never"),
    ).toBeTruthy();
    expect(screen.getByText("Unverified app")).toBeTruthy();
    expect(
      screen.getByText(
        "Gave its name as “Claude” · Returns to connector.example.net · Read · Write · Connected not-a-timestamp · Last used Never",
      ),
    ).toBeTruthy();
    expect(screen.getAllByRole("button", { name: "Revoke" })).toHaveLength(3);
  });
});
