import { describe, expect, it } from "vitest";

import { finalLanguageEngine, localLanguageEngine } from "./transcriptionEngines";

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
