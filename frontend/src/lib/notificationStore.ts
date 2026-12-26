import { useMemo } from 'react';
import { create } from 'zustand';
import { persist } from 'zustand/middleware';

import { isRecord } from '@/lib/errors';
import { useSessionStore } from '@/lib/session';

export type NotificationType = 'success' | 'error' | 'warning' | 'info';

/** How long a transient notification stays on screen. */
export const TRANSIENT_NOTIFICATION_MS = 5000;

export interface NotificationAction {
  label: string;
  onClick: () => void;
  /** Primary for the action the notification is asking for; secondary otherwise. */
  variant?: 'primary' | 'secondary';
  /** Remove the notification once the action runs. Defaults to true. */
  dismisses?: boolean;
  /** Takes the user to another page, so a page with unsaved notes asks first. */
  leavesPage?: boolean;
}

/**
 * Notifications come in two kinds:
 *
 * - Transient (the default) disappear after TRANSIENT_NOTIFICATION_MS, or
 *   sooner from their close button.
 * - Persistent (`persistent: true`) stay until dismissed. They usually carry
 *   `actions`, at least one of which dismisses them, beside the close button.
 */
export interface Notification {
  id: string;
  type: NotificationType;
  message: string;
  timestamp: number;
  /** Who was signed in when it was made; null before the server has said. */
  account: number | null;
  persistent?: boolean;
  actions?: NotificationAction[];
  /** Runs when the close button dismisses the notification, not when an action does. */
  onClose?: () => void;
  /** How long a transient notification stays, if not TRANSIENT_NOTIFICATION_MS. */
  durationMs?: number;
}

export type NewNotification = Omit<Notification, 'id' | 'timestamp' | 'account'> & {
  /** A stable id. While a notification with this id is on screen, adding it again does nothing. */
  id?: string;
};

/** What the history keeps: the record, without the handlers that only work while it is on screen. */
export type NotificationRecord = Omit<Notification, 'actions' | 'onClose'>;

const newId = () => Math.random().toString(36).substring(7);

// History entries get their own id: a notification with a stable id can be
// shown, and so recorded, more than once.
function toRecord({ type, message, timestamp, account, persistent }: Notification): NotificationRecord {
  return { id: newId(), type, message, timestamp, account, persistent };
}

const STORAGE_KEY = 'nojoin-notifications';

/**
 * The stored entries that name their account. Those of releases before 4.3.0
 * name none, so they are dropped.
 */
function ownedRecords(persisted: unknown): NotificationRecord[] {
  const history = isRecord(persisted) && Array.isArray(persisted.history) ? persisted.history : [];
  return history.filter((entry) => isRecord(entry) && typeof entry.account === 'number');
}

interface NotificationState {
  activeNotifications: Notification[];
  history: NotificationRecord[];

  addNotification: (notification: NewNotification) => string;
  dismissToast: (id: string) => void;
  clearHistory: () => void;
  removeActiveNotification: (id: string) => void;
}

export const useNotificationStore = create<NotificationState>()(
  persist(
    (set, get) => ({
      activeNotifications: [],
      history: [],

      addNotification: (notification) => {
        const id = notification.id ?? newId();
        if (get().activeNotifications.some((active) => active.id === id)) {
          return id;
        }

        const newNotification: Notification = {
          ...notification,
          id,
          timestamp: Date.now(),
          account: useSessionStore.getState().userId,
        };

        set((state) => ({
          activeNotifications: [...state.activeNotifications, newNotification],
          // The last 100. One made before the account is known is nobody's to keep.
          history:
            newNotification.account === null
              ? state.history
              : [toRecord(newNotification), ...state.history].slice(0, 100),
        }));

        if (!notification.persistent) {
          // Removes this instance only, so a reused id added again after an
          // early close keeps its own full timeout.
          setTimeout(() => {
            set((state) => ({
              activeNotifications: state.activeNotifications.filter((n) => n !== newNotification),
            }));
          }, notification.durationMs ?? TRANSIENT_NOTIFICATION_MS);
        }

        return id;
      },

      dismissToast: (id) => {
        // Nothing to remove changes nothing: no new array, so no subscriber
        // re-renders and nothing is persisted.
        if (!get().activeNotifications.some((n) => n.id === id)) return;
        set((state) => ({
          activeNotifications: state.activeNotifications.filter((n) => n.id !== id),
        }));
      },

      removeActiveNotification: (id) => {
        if (!get().activeNotifications.some((n) => n.id === id)) return;
        set((state) => ({
          activeNotifications: state.activeNotifications.filter((n) => n.id !== id),
        }));
      },

      clearHistory: () => {
        set({ history: [] });
      },
    }),
    {
      name: STORAGE_KEY,
      partialize: (state) => ({
        history: state.history,
      }),
      merge: (persisted, current) => ({ ...current, history: ownedRecords(persisted) }),
    }
  )
);

/** The notification history of the account signed in, and of no other. */
export const useOwnNotificationHistory = (): NotificationRecord[] => {
  const account = useSessionStore((state) => state.userId);
  const history = useNotificationStore((state) => state.history);
  return useMemo(() => history.filter((entry) => entry.account === account), [history, account]);
};

// Once the server names who is signed in, what another account left goes.
useSessionStore.subscribe(({ userId }, previous) => {
  if (userId === null || userId === previous.userId) return;
  useNotificationStore.setState((state) => ({
    activeNotifications: state.activeNotifications.filter(
      ({ account }) => account === null || account === userId,
    ),
    history: state.history.filter(({ account }) => account === userId),
  }));
});

// Another tab signed out, or added to the history: this tab follows, or its
// next write would put back what that one removed.
if (typeof window !== 'undefined') {
  window.addEventListener('storage', ({ key }) => {
    if (key === STORAGE_KEY) void useNotificationStore.persist.rehydrate();
  });
}
