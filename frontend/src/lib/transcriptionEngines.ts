import type { LanguageRegistry, Settings } from "@/types";

/** An engine the language registry describes. */
export type LanguageEngine = keyof LanguageRegistry["engine_capabilities"];

/** The engine name of the transcription endpoint (#1086). */
export const ENDPOINT_ENGINE = "openai_compatible";

/** A local engine's name, or Whisper for anything else. */
export const localLanguageEngine = (backend: string | undefined): LanguageEngine =>
  backend === "canary" || backend === "parakeet" ? backend : "whisper";

/**
 * The engine whose languages a final transcript follows. With the
 * transcription endpoint on, that is the endpoint, which takes Whisper's
 * languages and can detect one; otherwise the local engine.
 */
export const finalLanguageEngine = (
  settings: Pick<Settings, "transcription_backend" | "transcription_endpoint_enabled">,
): LanguageEngine =>
  settings.transcription_endpoint_enabled
    ? "whisper"
    : localLanguageEngine(settings.transcription_backend);
