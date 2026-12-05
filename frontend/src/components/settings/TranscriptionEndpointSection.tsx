"use client";

import { ButtonBase, InputBase } from "@/components/ui/nativeBases";
import { useState } from "react";

import { Switch } from "@/components/ui/Switch";
import { loadingButtonProps } from "@/components/ui/loadingButton";
import { checkTranscriptionEndpoint } from "@/lib/api";
import { getErrorMessage } from "@/lib/errors";
import { useNotificationStore } from "@/lib/notificationStore";
import { useOnDepsChange } from "@/lib/useOnDepsChange";
import type { Settings, TranscriptionEndpointCheck } from "@/types";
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
  SETTINGS_VALUE_CLASS,
} from "./settingsControls";

interface EndpointForm {
  enabled: boolean;
  url: string;
  model: string;
}

const formFrom = (settings: Settings): EndpointForm => ({
  enabled: settings.transcription_endpoint_enabled === true,
  url: settings.transcription_endpoint_url || "",
  model: settings.transcription_endpoint_model || "",
});

/** The address as the server stores it: trimmed, without a trailing slash. */
const normaliseUrl = (value: string): string => value.trim().replace(/\/+$/, "");

interface TranscriptionEndpointSectionProps {
  settings: Settings;
  /** Save immediately; rejects with the server's reason when a value is refused. */
  onPersist: (next: Settings) => Promise<void>;
  /** Put the page's settings back to the saved values after a refused save. */
  onRevert: (saved: Settings) => void;
}

/**
 * Admin-only: the OpenAI-compatible transcription endpoint (#1086).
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
  useOnDepsChange([saved.enabled, saved.url, saved.model], () => {
    setForm(saved);
    setCheck(null);
  });

  const candidate: EndpointForm = {
    enabled: form.enabled,
    url: normaliseUrl(form.url),
    model: form.model.trim(),
  };
  const dirty =
    candidate.enabled !== saved.enabled ||
    candidate.url !== saved.url ||
    candidate.model !== saved.model;
  useSettingsDraft("transcription-endpoint", dirty);

  const complete = Boolean(candidate.url && candidate.model);
  const keyStatus = settings.transcription_endpoint_api_key
    ? `Set (${settings.transcription_endpoint_api_key})`
    : "Not set";

  const save = async () => {
    setSaving(true);
    const before = settings;
    try {
      await onPersist({
        ...settings,
        transcription_endpoint_enabled: candidate.enabled,
        transcription_endpoint_url: candidate.url,
        transcription_endpoint_model: candidate.model,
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
      description="Send each recording's audio to an OpenAI-compatible speech-to-text service for its final transcript, instead of the engine above. Live captions and speaker detection stay on this server."
      badge={
        <SettingsStatusBadge tone={saved.enabled ? "warning" : "neutral"}>
          {saved.enabled ? "On" : "Off"}
        </SettingsStatusBadge>
      }
    >
      <SettingsBlock>
        <SettingsCallout tone="warning" title="Meeting audio leaves this server">
          While this is on, the audio of every recording processed on this
          installation is uploaded to the address below, and that service&apos;s
          own terms and retention apply to it. Turn it on only for a service
          you trust with your meetings.
        </SettingsCallout>
      </SettingsBlock>

      <SettingsRow
        label="Send final transcripts to the endpoint"
        labelId="transcription-endpoint-enabled-label"
        descriptionId="transcription-endpoint-enabled-help"
        description="Needs an address and a model. A recording can still be reprocessed with a local engine."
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
        label="Address"
        controlId="transcription-endpoint-url"
        description="The API's base address. Nojoin posts the audio to /audio/transcriptions under it."
        controlClassName={SETTINGS_CONTROL_COLUMN_WIDE}
      >
        <InputBase
          data-ui-fill="control"
          data-ui-disabled-fill="control-disabled"
          data-ui-border="full"
          id="transcription-endpoint-url"
          aria-describedby="transcription-endpoint-url-help"
          type="url"
          inputMode="url"
          value={form.url}
          onChange={(event) => setForm({ ...form, url: event.target.value })}
          placeholder="https://api.openai.com/v1"
          className={`${SETTINGS_INPUT_CLASS} font-mono`}
          autoComplete="off"
          spellCheck={false}
        />
      </SettingsRow>

      <SettingsRow
        label="Model"
        controlId="transcription-endpoint-model"
        description="A model that answers with timestamps (verbose_json), such as whisper-1."
        controlClassName={SETTINGS_CONTROL_COLUMN_WIDE}
      >
        <InputBase
          data-ui-fill="control"
          data-ui-disabled-fill="control-disabled"
          data-ui-border="full"
          id="transcription-endpoint-model"
          aria-describedby="transcription-endpoint-model-help"
          type="text"
          value={form.model}
          onChange={(event) => setForm({ ...form, model: event.target.value })}
          placeholder="whisper-1"
          className={`${SETTINGS_INPUT_CLASS} font-mono`}
          autoComplete="off"
          spellCheck={false}
        />
      </SettingsRow>

      <SettingsRow
        label="API key"
        description="Set by TRANSCRIPTION_ENDPOINT_API_KEY in .env. A server that needs no key works without one."
      >
        <p className={`${SETTINGS_VALUE_CLASS} font-mono`}>{keyStatus}</p>
      </SettingsRow>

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
            {...loadingButtonProps(
              testing,
              dirty || !saved.url || !saved.model,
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
              !dirty || (candidate.enabled && !complete),
              () => void save(),
            )}
            className={SETTINGS_BUTTON_PRIMARY}
          >
            {saving ? "Saving..." : "Save"}
          </ButtonBase>
        </div>
        {candidate.enabled && !complete && (
          <p className="text-right text-sm text-status-warning-fg">
            Add an address and a model to turn the endpoint on.
          </p>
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
