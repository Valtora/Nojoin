import type { LanguageRegistry, Settings, TranscriptionEndpointProvider } from "@/types";

/** An engine the language registry describes. */
export type LanguageEngine = keyof LanguageRegistry["engine_capabilities"];

/** The OpenAI-compatible provider's engine name, the endpoint before #1150. */
export const ENDPOINT_ENGINE = "openai_compatible";

/** The transcription endpoint's providers, in the order Settings lists them. */
export const ENDPOINT_PROVIDERS: readonly TranscriptionEndpointProvider[] = [
  "ovh",
  "cloudflare",
  "openai_compatible",
];

export const ENDPOINT_PROVIDER_LABELS: Record<TranscriptionEndpointProvider, string> = {
  ovh: "OVHcloud AI Endpoints",
  cloudflare: "Cloudflare Workers AI",
  openai_compatible: "OpenAI-compatible service",
};

/** Whether an engine name is one of the transcription endpoint's providers. */
export const isEndpointEngine = (value: string): value is TranscriptionEndpointProvider =>
  (ENDPOINT_PROVIDERS as readonly string[]).includes(value);

/** The saved provider; anything unset or unknown is the OpenAI-compatible one. */
export const endpointProvider = (
  settings: Pick<Settings, "transcription_endpoint_provider">,
): TranscriptionEndpointProvider => {
  const value = settings.transcription_endpoint_provider;
  return value && isEndpointEngine(value) ? value : ENDPOINT_ENGINE;
};

/** The model the saved provider runs. */
export const endpointModel = (settings: Settings): string => {
  switch (endpointProvider(settings)) {
    case "ovh":
      return settings.transcription_endpoint_ovh_model || "";
    case "cloudflare":
      return settings.transcription_endpoint_cloudflare_model || "";
    default:
      return settings.transcription_endpoint_model || "";
  }
};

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
