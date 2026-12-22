// @vitest-environment node

import { describe, expect, it } from "vitest";

import type { CliOAuthStatus, Settings } from "@/types";
import {
  getSecondaryProviderGap,
  isServerProviderConfigured,
  resolveAiAvailability,
} from "./aiAvailability";

const base = (overrides: Partial<Settings> = {}): Settings =>
  ({ ...overrides }) as Settings;

const SERVER_READY: Partial<Settings> = {
  llm_provider: "gemini",
  gemini_api_key: "k",
  gemini_model: "gemini-x",
};

const cliStatus = (connected: boolean): CliOAuthStatus => ({
  providers: [
    { provider: "claude_code", connected: false, status: "not_connected" },
    {
      provider: "codex",
      connected,
      status: connected ? "active" : "not_connected",
    },
  ],
});

describe("isServerProviderConfigured", () => {
  it("checks the credential for the active provider", () => {
    expect(
      isServerProviderConfigured(
        base({
          llm_provider: "openai",
          openai_api_key: "k",
          openai_model: "gpt-x",
        }),
      ),
    ).toBe(true);
    expect(
      isServerProviderConfigured(
        base({ llm_provider: "openai", openai_model: "gpt-x" }),
      ),
    ).toBe(false);
    expect(
      isServerProviderConfigured(
        base({
          llm_provider: "anthropic",
          anthropic_api_key: "k",
          anthropic_model: "claude-x",
        }),
      ),
    ).toBe(true);
  });

  it("treats an unrecognised provider as unconfigured", () => {
    expect(
      isServerProviderConfigured(
        base({ llm_provider: "mystery", gemini_api_key: "k" }),
      ),
    ).toBe(false);
  });
});

describe("resolveAiAvailability", () => {
  it("enables a connected subscription with no server provider (issue #138)", () => {
    expect(
      resolveAiAvailability(
        base({ usage_model: "cli_oauth" }),
        cliStatus(true),
      ),
    ).toEqual({ available: true });
  });

  it("reports a missing subscription status as disconnected, not unconfigured", () => {
    expect(
      resolveAiAvailability(base({ usage_model: "cli_oauth" }), null),
    ).toEqual({ available: false, reason: "subscription_disconnected" });
  });

  it("leaves the legacy no-op usage models on the server path", () => {
    for (const usage_model of ["ollama", "byok"] as const) {
      expect(resolveAiAvailability(base({ usage_model }), null)).toEqual({
        available: false,
        reason: "server_unconfigured",
      });
      expect(
        resolveAiAvailability(base({ ...SERVER_READY, usage_model }), null),
      ).toEqual({ available: true });
    }
  });
});

describe("getSecondaryProviderGap", () => {
  it("has no gap when no fallback is configured", () => {
    expect(getSecondaryProviderGap(base(SERVER_READY))).toBeNull();
  });
});
