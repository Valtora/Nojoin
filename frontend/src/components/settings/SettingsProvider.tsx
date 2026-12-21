"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";

import { getSettings, getUserMe, updateSettings } from "@/lib/api";
import { validateProcessingTuning } from "@/lib/processingTuning";
import { isAdministrator } from "@/lib/roles";
import { isValidUrl } from "@/lib/validation";
import { isValidTimeZone, setCachedUserTimeZone } from "@/lib/timezone";
import { Settings, UserRole } from "@/types";

import type { SettingsViewer } from "./settingsCategories";
import SettingsAutosaveState, {
  type SettingsAutosaveSnapshot,
} from "./SettingsAutosaveState";
import { mergeAutosaveStates } from "./settingsState";
import useDebouncedAutosave from "./useDebouncedAutosave";

/**
 * Owns everything a settings page needs, at the layout level.
 *
 * This lives above the category routes on purpose. `useDebouncedAutosave`
 * cancels its pending timer on unmount and does not flush, so a hook owned by a
 * route component would silently discard an edit made within a second of
 * navigating to another category. Because the layout does not remount when the
 * route below it changes, one provider here keeps the debounce, the settings
 * object and the save status alive across navigation, and issues exactly one
 * GET /settings per session rather than one per category visited.
 *
 * The page holds every setting from that one GET, but a save posts only the
 * keys that differ from what it last loaded or saved. The API keeps every key
 * a save leaves out, so a page left open does not put its older copy of a
 * setting back over one changed since: in another tab, by another
 * administrator, or from a recording page.
 */

interface SettingsContextValue {
  settings: Settings;
  /** Debounced apply for continuous controls: sliders, numbers, text. */
  updateSetting: (next: Settings) => void;
  /** Immediate save for discrete controls: selects, switches, radios. */
  persistNow: (next: Settings) => Promise<void>;
  /** An Owner, an Admin or the superuser. */
  isAdmin: boolean;
  /**
   * The account created at first-run setup, the only one the API lets edit
   * other accounts, back up and restore, and read the logs.
   */
  isSuperuser: boolean;
  /** The signed-in account's role, null until it has loaded. */
  role: UserRole | null;
  /** `isAdmin` and `isSuperuser` together, for the category and registry filters. */
  viewer: SettingsViewer;
  userId: number | null;
  username: string | null;
  setUsername: (username: string) => void;
  forcePasswordChange: boolean;
  loading: boolean;
  autosave: SettingsAutosaveSnapshot;
  /** Account settings save on their own schedule; their status merges into the footer. */
  setAccountAutosaveState: (snapshot: SettingsAutosaveSnapshot | null) => void;
  /** A form that saves on a button reports whether it holds unsaved edits. */
  setDraftDirty: (key: string, dirty: boolean) => void;
}

const SettingsContext = createContext<SettingsContextValue | null>(null);

export function useSettingsContext(): SettingsContextValue {
  const context = useContext(SettingsContext);

  if (!context) {
    throw new Error("useSettingsContext must be used within a SettingsProvider");
  }

  return context;
}

function validateSettings(settings: Settings): string | null {
  if (
    settings.whisper_model_size &&
    !["tiny", "base", "small", "medium", "large", "turbo"].includes(
      settings.whisper_model_size,
    )
  ) {
    return "Choose one of the listed Whisper sizes.";
  }
  if (settings.theme && !["dark", "light"].includes(settings.theme)) {
    return "Choose one of the listed themes.";
  }
  if (
    settings.llm_provider &&
    !["gemini", "openai", "anthropic", "ollama"].includes(settings.llm_provider)
  ) {
    return "Choose one of the listed AI providers.";
  }
  if (settings.ollama_api_url && !isValidUrl(settings.ollama_api_url)) {
    return "The Ollama address is not a valid web address.";
  }
  if (settings.timezone && !isValidTimeZone(settings.timezone)) {
    return "Choose a timezone from the list, such as Europe/London.";
  }
  if (
    settings.meeting_edge_context_level !== undefined &&
    (settings.meeting_edge_context_level < 1 ||
      settings.meeting_edge_context_level > 5)
  ) {
    return "Technical context must be between 1 and 5.";
  }
  return validateProcessingTuning(settings);
}

/** The keys of `next` whose values differ from `saved`, compared as JSON. */
function changedSettings(next: Settings, saved: Settings): Settings {
  return Object.fromEntries(
    Object.entries(next).filter(
      ([key, value]) => JSON.stringify(value) !== JSON.stringify(saved[key]),
    ),
  );
}

export default function SettingsProvider({ children }: { children: ReactNode }) {
  const [settings, setSettings] = useState<Settings>({});
  // What the server held when this page last loaded or saved, which each save
  // is compared against. It moves only when a save succeeds, so a failed
  // change goes again with the next one.
  const savedSettingsRef = useRef<Settings>({});
  const [loading, setLoading] = useState(true);
  const [isAdmin, setIsAdmin] = useState(false);
  const [isSuperuser, setIsSuperuser] = useState(false);
  const [role, setRole] = useState<UserRole | null>(null);
  const [userId, setUserId] = useState<number | null>(null);
  const [username, setUsername] = useState<string | null>(null);
  const [forcePasswordChange, setForcePasswordChange] = useState(false);
  const [accountAutosaveState, setAccountAutosaveState] =
    useState<SettingsAutosaveSnapshot | null>(null);
  const [drafts, setDrafts] = useState<ReadonlySet<string>>(() => new Set());

  const setDraftDirty = useCallback((key: string, dirty: boolean) => {
    setDrafts((previous) => {
      if (previous.has(key) === dirty) {
        return previous;
      }
      const next = new Set(previous);
      if (dirty) {
        next.add(key);
      } else {
        next.delete(key);
      }
      return next;
    });
  }, []);

  const {
    autosaveState,
    markAsSaved,
    saveNow,
  } = useDebouncedAutosave<Settings>({
    value: settings,
    enabled: !loading && !forcePasswordChange,
    serialize: (value) => JSON.stringify(value),
    validate: validateSettings,
    save: async (value) => {
      const changes = changedSettings(value, savedSettingsRef.current);
      if (Object.keys(changes).length > 0) {
        await updateSettings(changes);
      }
      savedSettingsRef.current = value;
      setCachedUserTimeZone(value.timezone);
    },
    pendingMessage: "Changes pending...",
    savingMessage: "Saving changes...",
    savedMessage: "All changes saved",
    fallbackErrorMessage: "Could not save the settings.",
  });

  useEffect(() => {
    const load = async () => {
      try {
        const userData = await getUserMe();
        setUsername(userData.username);
        setIsAdmin(isAdministrator(userData));
        setIsSuperuser(userData.is_superuser);
        setRole(userData.role);
        setUserId(userData.id);

        if (userData.force_password_change) {
          setForcePasswordChange(true);
          markAsSaved({});
          setLoading(false);
          return;
        }

        const settingsData = (await getSettings()) || {};
        savedSettingsRef.current = settingsData;
        setSettings(settingsData);
        setCachedUserTimeZone(settingsData.timezone);
        setForcePasswordChange(false);
        markAsSaved(settingsData);
      } catch (error) {
        console.error("Failed to load settings", error);
        markAsSaved({});
      }

      setLoading(false);
    };

    load();
  }, [markAsSaved]);

  const persistNow = useCallback(
    async (next: Settings) => {
      setSettings(next);
      if (forcePasswordChange) {
        return;
      }
      await saveNow(next);
    },
    [forcePasswordChange, saveNow],
  );

  const viewer = useMemo<SettingsViewer>(
    () => ({ isAdmin, isSuperuser }),
    [isAdmin, isSuperuser],
  );

  const value = useMemo<SettingsContextValue>(() => {
    const autosave: SettingsAutosaveSnapshot = forcePasswordChange
      ? { status: "blocked" }
      : mergeAutosaveStates(
          autosaveState,
          accountAutosaveState,
          drafts.size > 0 ? { status: "unsaved" } : null,
        );

    return {
      settings,
      updateSetting: setSettings,
      persistNow,
      isAdmin,
      isSuperuser,
      role,
      viewer,
      userId,
      username,
      setUsername,
      forcePasswordChange,
      loading,
      autosave,
      setAccountAutosaveState,
      setDraftDirty,
    };
  }, [
    accountAutosaveState,
    autosaveState,
    drafts,
    forcePasswordChange,
    isAdmin,
    isSuperuser,
    loading,
    persistNow,
    role,
    setDraftDirty,
    settings,
    userId,
    username,
    viewer,
  ]);

  return (
    <SettingsContext.Provider value={value}>
      {children}
    </SettingsContext.Provider>
  );
}

/**
 * Reports a button-saved form's unsaved edits to the footer while it is
 * mounted. Outside a settings page it does nothing, so a form can be reused.
 */
export function useSettingsDraft(key: string, dirty: boolean): void {
  const setDraftDirty = useContext(SettingsContext)?.setDraftDirty;

  useEffect(() => {
    setDraftDirty?.(key, dirty);
  }, [dirty, key, setDraftDirty]);

  useEffect(() => () => setDraftDirty?.(key, false), [key, setDraftDirty]);
}

export function SettingsAutosaveFooter() {
  const { autosave } = useSettingsContext();

  return (
    <SettingsAutosaveState status={autosave.status} message={autosave.message} />
  );
}
