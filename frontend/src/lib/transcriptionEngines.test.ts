import { describe, expect, it } from "vitest";

import type { TranscriptionEndpointProvider } from "@/types";

import {
  endpointModel,
  endpointProvider,
  finalLanguageEngine,
  localLanguageEngine,
} from "./transcriptionEngines";

describe("transcription engine languages", () => {
  it.each([
    ["canary", "canary"],
    ["parakeet", "parakeet"],
    ["whisper", "whisper"],
    [undefined, "whisper"],
    ["something-new", "whisper"],
  ])("reads the local engine %s as %s", (backend, engine) => {
    expect(localLanguageEngine(backend)).toBe(engine);
  });

  it("follows the local engine while the endpoint is off", () => {
    expect(
      finalLanguageEngine({ transcription_backend: "parakeet", transcription_endpoint_enabled: false }),
    ).toBe("parakeet");
  });

  it("follows Whisper's languages while the endpoint writes final transcripts", () => {
    expect(
      finalLanguageEngine({ transcription_backend: "parakeet", transcription_endpoint_enabled: true }),
    ).toBe("whisper");
  });
});

describe("transcription endpoint provider", () => {
  const models = {
    transcription_endpoint_model: "whisper-1",
    transcription_endpoint_ovh_model: "whisper-large-v3-turbo",
    transcription_endpoint_cloudflare_model: "@cf/openai/whisper-large-v3-turbo",
  };

  it.each([
    [undefined, "openai_compatible", "whisper-1"],
    ["something-new", "openai_compatible", "whisper-1"],
    ["ovh", "ovh", "whisper-large-v3-turbo"],
    ["cloudflare", "cloudflare", "@cf/openai/whisper-large-v3-turbo"],
  ])("reads the saved provider %s as %s, running %s", (saved, provider, model) => {
    const settings = {
      ...models,
      // An unknown value can still come back from an older or newer server.
      transcription_endpoint_provider: saved as TranscriptionEndpointProvider | undefined,
    };
    expect(endpointProvider(settings)).toBe(provider);
    expect(endpointModel(settings)).toBe(model);
  });
});
