"use client";

import { useState } from "react";

import AiAnalysisLimitSection from "@/components/settings/AiAnalysisLimitSection";
import InvitesTab from "@/components/settings/InvitesTab";
import SettingsCategoryLayout from "@/components/settings/SettingsCategoryLayout";
import UsersTab from "@/components/settings/UsersTab";

export default function UsersSettingsPage() {
  // A new key reads the invitations again.
  const [invitationsKey, setInvitationsKey] = useState(0);

  return (
    <SettingsCategoryLayout categoryId="users">
      <UsersTab onInvitationsRevoked={() => setInvitationsKey((key) => key + 1)} />
      <InvitesTab key={invitationsKey} />
      <AiAnalysisLimitSection />
    </SettingsCategoryLayout>
  );
}
