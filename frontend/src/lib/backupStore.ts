import { create } from 'zustand';
import { persist } from 'zustand/middleware';

import { persistedStorage } from '@/lib/browserStorage';
import { useSessionStore } from '@/lib/session';
import type { BackupExport } from '@/lib/api';

export const BACKUP_STORE_KEY = 'nojoin-backup-store';

export interface BackupProgress {
    /** Human-readable phase, e.g. "Compressing audio (12 of 340)". */
    status: string;
    /** Coarse phase name, without the counts. */
    stage?: string | null;
    current?: number | null;
    total?: number | null;
}

interface BackupState {
    /** The account whose backup the rest is about. */
    account: number | null;
    /** The backup build this browser is waiting for. */
    taskId: string | null;
    /** Latest reported progress, or null when no export is running. */
    progress: BackupProgress | null;
    /** A finished backup this browser asked for, until it is downloaded or dismissed. */
    readyExport: BackupExport | null;
    setTaskId: (id: string | null) => void;
    setProgress: (progress: BackupProgress | null) => void;
    setReadyExport: (readyExport: BackupExport | null) => void;
}

/**
 * The task id and the ready backup are persisted, so a long export survives a reload
 * and its notification is still waiting when the person comes back hours later. The
 * server decides when a task is lost, so no start time is kept here.
 *
 * Progress is not persisted. It is re-reported within one poll interval of a reload,
 * and a stale figure restored from storage would be worse than none.
 *
 * All of it belongs to the account that follows the backup here, by asking for it or by
 * opening the backup settings while it is made: it waits through that account's own
 * sign-out, and goes when another account signs in.
 */
export const useBackupStore = create<BackupState>()(
    persist(
        (set) => ({
            account: null,
            taskId: null,
            progress: null,
            readyExport: null,
            setTaskId: (id) =>
                set({
                    taskId: id,
                    progress: null,
                    ...(id === null ? {} : { account: useSessionStore.getState().userId }),
                }),
            setProgress: (progress) => set({ progress }),
            setReadyExport: (readyExport) => set({ readyExport }),
        }),
        {
            name: BACKUP_STORE_KEY,
            storage: persistedStorage(),
            partialize: (state) => ({
                account: state.account,
                taskId: state.taskId,
                readyExport: state.readyExport,
            }),
        }
    )
);

const dropAnotherAccounts = ({ userId }: { userId: number | null }) => {
    const { account, taskId, readyExport } = useBackupStore.getState();
    if (userId === null || account === userId || (!taskId && !readyExport)) return;
    useBackupStore.setState({ account: null, taskId: null, progress: null, readyExport: null });
};
dropAnotherAccounts(useSessionStore.getState());
useSessionStore.subscribe(dropAnotherAccounts);

/** Whether the account signed in is the one that follows the backup here. */
export const useOwnsBackup = (): boolean => {
    const userId = useSessionStore((state) => state.userId);
    const account = useBackupStore((state) => state.account);
    return userId !== null && account === userId;
};
