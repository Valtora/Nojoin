"use client";

import AiLanguageSection from "@/components/settings/AiLanguageSection";
import AiTranscriptionSection from "@/components/settings/AiTranscriptionSection";
import GlossarySection from "@/components/settings/GlossarySection";
import LineBreakPauseSettings from "@/components/settings/LineBreakPauseSettings";
import SettingsAdvancedSection from "@/components/settings/SettingsAdvancedSection";
import SettingsCategoryLayout from "@/components/settings/SettingsCategoryLayout";
import TranscriptionEndpointSection from "@/components/settings/TranscriptionEndpointSection";
import { useSettingsContext } from "@/components/settings/SettingsProvider";
import { useAISettingsModels } from "@/components/settings/useAISettingsModels";

export default function TranscriptionSettingsPage() {
  const { settings, updateSetting, persistNow, isAdmin } = useSettingsContext();
  const models = useAISettingsModels({ settings, isAdmin });

  return (
    <SettingsCategoryLayout categoryId="transcription">
      <AiLanguageSection
        settings={settings}
        onPersist={persistNow}
        languageRegistry={models.languageRegistry}
      />

      <GlossarySection
        settings={settings}
        onUpdate={updateSetting}
        isAdmin={isAdmin}
      />

      <LineBreakPauseSettings settings={settings} onUpdate={updateSetting} />

      {isAdmin && (
        <SettingsAdvancedSection categoryId="transcription">
          <AiTranscriptionSection
            settings={settings}
            onPersist={persistNow}
            isAdmin={isAdmin}
            models={models}
          />
          <TranscriptionEndpointSection
            settings={settings}
            onPersist={persistNow}
            onRevert={updateSetting}
          />
        </SettingsAdvancedSection>
      )}
    </SettingsCategoryLayout>
  );
}
