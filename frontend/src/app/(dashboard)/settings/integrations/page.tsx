"use client";

import AssistantChangesSettings from "@/components/settings/AssistantChangesSettings";
import CalendarConnectionsSettings from "@/components/settings/CalendarConnectionsSettings";
import CalendarProviderSettings from "@/components/settings/CalendarProviderSettings";
import CalendarSendApprovalsSettings from "@/components/settings/CalendarSendApprovalsSettings";
import ConnectedAppsSettings from "@/components/settings/ConnectedAppsSettings";
import SettingsAdvancedSection from "@/components/settings/SettingsAdvancedSection";
import SettingsCategoryLayout from "@/components/settings/SettingsCategoryLayout";
import { useSettingsContext } from "@/components/settings/SettingsProvider";

export default function IntegrationsSettingsPage() {
  const { isAdmin } = useSettingsContext();

  return (
    <SettingsCategoryLayout categoryId="integrations">
      {/* First: what waits for a decision, where Review lands with nothing
          loading above it to push it out of view. */}
      <CalendarSendApprovalsSettings />
      <CalendarConnectionsSettings />
      <AssistantChangesSettings />
      <ConnectedAppsSettings />

      {isAdmin && (
        <SettingsAdvancedSection categoryId="integrations">
          <CalendarProviderSettings />
        </SettingsAdvancedSection>
      )}
    </SettingsCategoryLayout>
  );
}
