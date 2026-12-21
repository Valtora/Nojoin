"use client";

import { ButtonBase, InputBase, SelectBase } from "@/components/ui/nativeBases";
import { useState } from "react";

import { Switch } from "@/components/ui/Switch";
import { loadingButtonProps } from "@/components/ui/loadingButton";
import { checkTranscriptionEndpoint } from "@/lib/api";
import { getErrorMessage } from "@/lib/errors";
import { useNotificationStore } from "@/lib/notificationStore";
import {
  ENDPOINT_PROVIDER_LABELS,
  ENDPOINT_PROVIDERS,
  endpointProvider,
} from "@/lib/transcriptionEngines";
import { useOnDepsChange } from "@/lib/useOnDepsChange";
import type {
  Settings,
  TranscriptionEndpointCheck,
  TranscriptionEndpointProvider,
} from "@/types";
import SettingsBlock from "./SettingsBlock";
import SettingsCallout from "./SettingsCallout";
import SettingsCard from "./SettingsCard";
import { useSettingsDraft } from "./SettingsProvider";
import SettingsRow from "./SettingsRow";
import SettingsStatusBadge from "./SettingsStatusBadge";
import {
  SETTINGS_BUTTON_PRIMARY,
  SETTINGS_BUTTON_SECONDARY,
  SETTINGS_CONTROL_COLUMN_WIDE,
  SETTINGS_CONTROL_END,
  SETTINGS_INPUT_CLASS,
  SETTINGS_SELECT_CLASS,
  SETTINGS_VALUE_CLASS,
} from "./settingsControls";

interface EndpointForm {
  enabled: boolean;
  /** Live captions go to the endpoint too (#1143). */
  live: boolean;
  provider: TranscriptionEndpointProvider;
  url: string;
  model: string;
  ovhModel: string;
  cloudflareAccount: string;
  cloudflareModel: string;
}

type TextField = Exclude<keyof EndpointForm, "enabled" | "live" | "provider">;

const formFrom = (settings: Settings): EndpointForm => ({
  enabled: settings.transcription_endpoint_enabled === true,
  live: settings.transcription_endpoint_live_enabled === true,
  provider: endpointProvider(settings),
  url: settings.transcription_endpoint_url || "",
  model: settings.transcription_endpoint_model || "",
  ovhModel: settings.transcription_endpoint_ovh_model || "",
  cloudflareAccount: settings.transcription_endpoint_cloudflare_account_id || "",
  cloudflareModel: settings.transcription_endpoint_cloudflare_model || "",
});

/** The form as the server stores it: trimmed, the address without a trailing slash. */
const normalise = (form: EndpointForm): EndpointForm => ({
  ...form,
  url: form.url.trim().replace(/\/+$/, ""),
  model: form.model.trim(),
  ovhModel: form.ovhModel.trim(),
  cloudflareAccount: form.cloudflareAccount.trim().toLowerCase(),
  cloudflareModel: form.cloudflareModel.trim(),
});

const sameForm = (a: EndpointForm, b: EndpointForm): boolean =>
  (Object.keys(a) as (keyof EndpointForm)[]).every((key) => a[key] === b[key]);

/** Whether the provider has what it needs to run, besides its key. */
const complete = (form: EndpointForm): boolean => {
  switch (form.provider) {
    case "ovh":
      return Boolean(form.ovhModel);
    case "cloudflare":
      return Boolean(form.cloudflareAccount && form.cloudflareModel);
    default:
      return Boolean(form.url && form.model);
  }
};

// The server's rules for Cloudflare's fields (backend/utils/transcription_endpoint.py),
// so Save never sends a value the server refuses: a refused save puts the
// card back to the saved values, and what was typed would be lost.
const CLOUDFLARE_ACCOUNT_ID = /^[0-9a-f]{32}$/;
const CLOUDFLARE_MODEL_ID = /^@cf(?:\/[A-Za-z0-9][A-Za-z0-9._-]*)+$/;
const MAX_MODEL_LENGTH = 200;

/** Why the server would refuse the form, or null. */
const invalidReason = (form: EndpointForm): string | null => {
  // Hidden fields are sent too, so their reason names the provider.
  const subject = form.provider === "cloudflare" ? "The" : "The Cloudflare";
  if (form.cloudflareAccount && !CLOUDFLARE_ACCOUNT_ID.test(form.cloudflareAccount)) {
    return `${subject} account ID is 32 characters of 0-9 and a-f.`;
  }
  if (
    form.cloudflareModel &&
    (form.cloudflareModel.length > MAX_MODEL_LENGTH ||
      !CLOUDFLARE_MODEL_ID.test(form.cloudflareModel))
  ) {
    return `${subject} model is a Workers AI model ID starting with @cf/.`;
  }
  return null;
};

const MISSING: Record<TranscriptionEndpointProvider, string> = {
  ovh: "Add a model to turn the endpoint on.",
  cloudflare: "Add the account ID and a model to turn the endpoint on.",
  openai_compatible: "Add an address and a model to turn the endpoint on.",
};

/** Each provider's key: the masked setting, and where it comes from. */
const KEYS: Record<
  TranscriptionEndpointProvider,
  {
    setting: keyof Settings;
    label: string;
    description: string;
    /** The variable a provider cannot run without; the generic one may need no key. */
    required?: string;
  }
> = {
  ovh: {
    setting: "ovh_ai_endpoints_token",
    required: "OVH_AI_ENDPOINTS_TOKEN",
    label: "Access token",
    description:
      "Set by OVH_AI_ENDPOINTS_TOKEN in .env: an AI Endpoints access token from the OVHcloud Control Panel.",
  },
  cloudflare: {
    setting: "cf_workers_ai_token",
    required: "CF_WORKERS_AI_TOKEN",
    label: "API token",
    description:
      "Set by CF_WORKERS_AI_TOKEN in .env: a Cloudflare API token with Workers AI Read and Edit.",
  },
  openai_compatible: {
    setting: "transcription_endpoint_api_key",
    label: "API key",
    description:
      "Set by TRANSCRIPTION_ENDPOINT_API_KEY in .env. A server that needs no key works without one.",
  },
};

interface TranscriptionEndpointSectionProps {
  settings: Settings;
  /** Save immediately; rejects with the server's reason when a value is refused. */
  onPersist: (next: Settings) => Promise<void>;
  /** Put the page's settings back to the saved values after a refused save. */
  onRevert: (saved: Settings) => void;
}

/**
 * Admin-only: the transcription endpoint (#1086), its provider (#1150), and
 * whether it writes final transcripts, live captions (#1143) or both.
 *
 * A form with its own Save button, because an address is checked against the
 * outbound policy when it is saved, and autosaving each keystroke would refuse
 * every half-typed one. Test connection runs on the saved values, so it waits
 * until they are saved.
 */
export default function TranscriptionEndpointSection({
  settings,
  onPersist,
  onRevert,
}: TranscriptionEndpointSectionProps) {
  const saved = formFrom(settings);
  const [form, setForm] = useState<EndpointForm>(saved);
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [check, setCheck] = useState<TranscriptionEndpointCheck | null>(null);
  const { addNotification } = useNotificationStore();

  // The draft follows the saved values when they change: on load, and after
  // a save, which also makes the last test's result stale.
  useOnDepsChange(Object.values(saved), () => {
    setForm(saved);
    setCheck(null);
  });

  const candidate = normalise(form);
  const dirty = !sameForm(candidate, saved);
  useSettingsDraft("transcription-endpoint", dirty);

  const ready = complete(candidate);
  // Either switch sends audio, so either needs the provider's settings.
  const on = candidate.enabled || candidate.live;
  const savedOn = saved.enabled || saved.live;
  const invalid = invalidReason(candidate);
  const key = KEYS[candidate.provider];
  const keyValue = settings[key.setting];
  const keySet = typeof keyValue === "string" && Boolean(keyValue);
  const keyStatus = keySet ? `Set (${keyValue})` : "Not set";
  const notice = invalid ?? (on && !ready ? MISSING[candidate.provider] : null);

  const field = (name: TextField) => ({
    value: form[name],
    onChange: (event: { target: { value: string } }) =>
      setForm({ ...form, [name]: event.target.value }),
  });
  const textInput = (id: string, name: TextField, placeholder: string, type = "text") => (
    <InputBase
      data-ui-fill="control"
      data-ui-disabled-fill="control-disabled"
      data-ui-border="full"
      id={id}
      aria-describedby={`${id}-help`}
      type={type}
      inputMode={type === "url" ? "url" : undefined}
      {...field(name)}
      placeholder={placeholder}
      className={`${SETTINGS_INPUT_CLASS} font-mono`}
      autoComplete="off"
      spellCheck={false}
    />
  );

  const save = async () => {
    setSaving(true);
    const before = settings;
    try {
      await onPersist({
        ...settings,
        transcription_endpoint_enabled: candidate.enabled,
        transcription_endpoint_live_enabled: candidate.live,
        transcription_endpoint_provider: candidate.provider,
        transcription_endpoint_url: candidate.url,
        transcription_endpoint_model: candidate.model,
        transcription_endpoint_ovh_model: candidate.ovhModel,
        transcription_endpoint_cloudflare_account_id: candidate.cloudflareAccount,
        transcription_endpoint_cloudflare_model: candidate.cloudflareModel,
      });
      addNotification({ type: "success", message: "Transcription endpoint saved." });
    } catch (error: unknown) {
      // The page sends every setting with each save, so a refused value left
      // in place would be refused again with every later change.
      onRevert(before);
      addNotification({
        type: "error",
        message: getErrorMessage(error, "The transcription endpoint was not saved."),
      });
    } finally {
      setSaving(false);
    }
  };

  const runCheck = async () => {
    setTesting(true);
    setCheck(null);
    try {
      setCheck(await checkTranscriptionEndpoint());
    } catch (error: unknown) {
      setCheck({
        ok: false,
        message: getErrorMessage(error, "The test could not run."),
        word_timestamps: null,
      });
    } finally {
      setTesting(false);
    }
  };

  return (
    <SettingsCard
      id="transcription-endpoint"
      title="Transcription endpoint"
      description="Send each recording's audio to a hosted speech-to-text service for its final transcript, its live captions or both, instead of the engine above. Speaker detection stays on this server."
      badge={
        <SettingsStatusBadge tone={savedOn ? "warning" : "neutral"}>
          {savedOn ? "On" : "Off"}
        </SettingsStatusBadge>
      }
    >
      <SettingsBlock>
        <SettingsCallout tone="warning" title="Meeting audio leaves this server">
          While either switch is on, the audio of every recording on this
          installation is uploaded to the service below: once it is processed
          for final transcripts, and while the meeting runs for live captions.
          That service&apos;s own terms and retention apply to it. Turn it on
          only for a service you trust with your meetings.
        </SettingsCallout>
      </SettingsBlock>

      <SettingsRow
        label="Send final transcripts to the endpoint"
        labelId="transcription-endpoint-enabled-label"
        descriptionId="transcription-endpoint-enabled-help"
        description="Needs the provider's settings below. A recording can still be reprocessed with a local engine."
        controlClassName={SETTINGS_CONTROL_END}
      >
        <Switch
          checked={form.enabled}
          aria-labelledby="transcription-endpoint-enabled-label"
          aria-describedby="transcription-endpoint-enabled-help"
          onCheckedChange={(checked) => setForm({ ...form, enabled: checked })}
        />
      </SettingsRow>

      <SettingsRow
        label="Send live captions to the endpoint"
        labelId="transcription-endpoint-live-label"
        descriptionId="transcription-endpoint-live-help"
        description="For meetings started after it is on: up to one request every two seconds of a meeting, each with a few seconds of run-up before the new speech. Refining live words is off for these meetings. If the service fails, this server's engine writes the captions when its model is already downloaded; otherwise they pause."
        controlClassName={SETTINGS_CONTROL_END}
      >
        <Switch
          checked={form.live}
          aria-labelledby="transcription-endpoint-live-label"
          aria-describedby="transcription-endpoint-live-help"
          onCheckedChange={(checked) => setForm({ ...form, live: checked })}
        />
      </SettingsRow>

      <SettingsRow
        label="Provider"
        controlId="transcription-endpoint-provider"
        description="OVHcloud needs a model and a token, and Cloudflare an account ID, a model and a token. Any other service that follows OpenAI's audio/transcriptions API needs its address."
        controlClassName={SETTINGS_CONTROL_COLUMN_WIDE}
      >
        <SelectBase
          data-ui-fill="control"
          data-ui-disabled-fill="control-disabled"
          data-ui-border="full"
          id="transcription-endpoint-provider"
          aria-describedby="transcription-endpoint-provider-help"
          value={form.provider}
          onChange={(event) => {
            setForm({
              ...form,
              provider: event.target.value as TranscriptionEndpointProvider,
            });
            // A result for another provider would read as this one's.
            setCheck(null);
          }}
          className={SETTINGS_SELECT_CLASS}
        >
          {ENDPOINT_PROVIDERS.map((provider) => (
            <option key={provider} value={provider}>
              {ENDPOINT_PROVIDER_LABELS[provider]}
            </option>
          ))}
        </SelectBase>
      </SettingsRow>

      {form.provider === "ovh" && (
        <SettingsRow
          label="Model"
          controlId="transcription-endpoint-ovh-model"
          description="An OVHcloud speech-to-text model, such as whisper-large-v3-turbo. The audio goes to oai.endpoints.kepler.ai.cloud.ovh.net."
          controlClassName={SETTINGS_CONTROL_COLUMN_WIDE}
        >
          {textInput("transcription-endpoint-ovh-model", "ovhModel", "whisper-large-v3-turbo")}
        </SettingsRow>
      )}

      {form.provider === "cloudflare" && (
        <>
          <SettingsRow
            label="Account ID"
            controlId="transcription-endpoint-cloudflare-account"
            description="The 32-character Account ID on the Workers AI page of the Cloudflare dashboard."
            controlClassName={SETTINGS_CONTROL_COLUMN_WIDE}
          >
            {textInput(
              "transcription-endpoint-cloudflare-account",
              "cloudflareAccount",
              "0123456789abcdef0123456789abcdef",
            )}
          </SettingsRow>
          <SettingsRow
            label="Model"
            controlId="transcription-endpoint-cloudflare-model"
            description="A Workers AI Whisper model, such as @cf/openai/whisper-large-v3-turbo. The audio goes to api.cloudflare.com."
            controlClassName={SETTINGS_CONTROL_COLUMN_WIDE}
          >
            {textInput(
              "transcription-endpoint-cloudflare-model",
              "cloudflareModel",
              "@cf/openai/whisper-large-v3-turbo",
            )}
          </SettingsRow>
        </>
      )}

      {form.provider === "openai_compatible" && (
        <>
          <SettingsRow
            label="Address"
            controlId="transcription-endpoint-url"
            description="The API's base address. Nojoin posts the audio to /audio/transcriptions under it."
            controlClassName={SETTINGS_CONTROL_COLUMN_WIDE}
          >
            {textInput("transcription-endpoint-url", "url", "https://api.openai.com/v1", "url")}
          </SettingsRow>
          <SettingsRow
            label="Model"
            controlId="transcription-endpoint-model"
            description="A model that answers with timestamps (verbose_json), such as whisper-1."
            controlClassName={SETTINGS_CONTROL_COLUMN_WIDE}
          >
            {textInput("transcription-endpoint-model", "model", "whisper-1")}
          </SettingsRow>
        </>
      )}

      <SettingsRow label={key.label} description={key.description}>
        <p className={`${SETTINGS_VALUE_CLASS} font-mono`}>{keyStatus}</p>
      </SettingsRow>
      {on && key.required && !keySet && (
        <SettingsBlock>
          <p role="alert" className="text-sm text-status-warning-fg">
            {key.required} is not set, so{" "}
            {candidate.enabled
              ? "every final transcript would fail"
              : "live captions could not use the endpoint"}
            . Put the token in .env and run docker compose up -d.
          </p>
        </SettingsBlock>
      )}

      <SettingsBlock className="space-y-3">
        <div className="flex flex-wrap items-center justify-end gap-3">
          {dirty && (
            <span className="text-sm text-status-warning-fg">Unsaved changes</span>
          )}
          <ButtonBase
            data-ui-fill="card"
            data-ui-hover="inset"
            data-ui-active="inset"
            data-ui-border="full"
            chrome="action"
            type="button"
            // The page shows a save before the server has it, so a test
            // started during one would run on the old values.
            {...loadingButtonProps(
              testing,
              saving || dirty || !complete(saved),
              () => void runCheck(),
            )}
            className={SETTINGS_BUTTON_SECONDARY}
          >
            {testing ? "Testing..." : "Test connection"}
          </ButtonBase>
          <ButtonBase
            data-ui-fill="action"
            data-ui-hover="action-hover"
            data-ui-active="action-active"
            data-ui-border="full"
            chrome="action"
            type="button"
            {...loadingButtonProps(
              saving,
              !dirty || invalid !== null || (on && !ready),
              () => void save(),
            )}
            className={SETTINGS_BUTTON_PRIMARY}
          >
            {saving ? "Saving..." : "Save"}
          </ButtonBase>
        </div>
        {notice && (
          <p className="text-right text-sm text-status-warning-fg">{notice}</p>
        )}
        {check && (
          <div role="status">
            <SettingsCallout tone={check.ok ? "success" : "error"}>
              {check.message}
            </SettingsCallout>
          </div>
        )}
      </SettingsBlock>
    </SettingsCard>
  );
}
