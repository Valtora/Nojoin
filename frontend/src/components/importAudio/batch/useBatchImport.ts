'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { getImportFiles, getRecording, importAudio, importJoinedAudio } from '@/lib/api';
import { getErrorDetail, getErrorStatus } from '@/lib/errors';
import { JOINING_FILES_STEP, batchProblem, sortByFileDate } from '@/lib/importBatch';
import { isLegalAcceptanceRefusal } from '@/lib/legalAcceptance';
import { RecordingStatus, type ImportFile, type Recording } from '@/types';

import { isSettled } from './batchStatus';
import { applyTitlePattern } from './titlePattern';

/** Where one file's upload has got to. */
export type BatchUpload = 'ready' | 'waiting' | 'uploading' | 'uploaded' | 'failed';

export interface BatchItem {
  key: string;
  file: File;
  upload: BatchUpload;
  progress: number;
  error?: string;
  /** The recording the file became, imported on its own. */
  recordingId?: string;
}

export type BatchPhase = 'editing' | 'uploading' | 'done';

export interface BatchOptions {
  /** A title or a pattern with {file}, {n} and {date}; empty names each after its file. */
  title: string;
  tags: string[];
  maxSpeakers: number | null;
  language: string | null;
  timeZone: string;
}

/** What an import tells the dialog's caller once its recording exists. */
export interface ImportedAudio {
  /** The tags it put on the recording, creating any the user did not have. */
  tags: string[];
}

const POLL_MS = 4000;

const UPLOAD_FAILED = 'Upload failed. Please check your connection and try again.';

// The detail can be a list (a 422) or a coded object as well as text (#1008).
const describeFailure = (error: unknown): string => getErrorDetail(error) ?? UPLOAD_FAILED;

const titleFor = (options: BatchOptions, file: File, index: number): string | undefined =>
  applyTitlePattern(options.title, file, index, options.timeZone) || undefined;

/**
 * The state of a batch import (#993): its files in order, whether they are
 * joined, each file's upload, and the recordings made, which it reads every
 * few seconds until each has processed or failed. Files go one at a time. A
 * file that fails to send fails alone: imported separately it can be sent
 * again, joined it is left out with a note. `start` and `retry` reject only
 * when the terms of use are still to be accepted.
 */
export function useBatchImport(onImported?: (imported: ImportedAudio) => void) {
  const [items, setItems] = useState<BatchItem[]>([]);
  const [join, setJoin] = useState(false);
  const [phase, setPhase] = useState<BatchPhase>('editing');
  // Read recordings by id; null once one is gone.
  const [recordings, setRecordings] = useState<Record<string, Recording | null>>({});
  const [joinedId, setJoinedId] = useState<string | null>(null);
  const [joinedFiles, setJoinedFiles] = useState<ImportFile[]>([]);
  const [failure, setFailure] = useState<string | null>(null);
  const reordered = useRef(false);
  const nextKey = useRef(0);
  const joinedFilesSettled = useRef(false);

  const update = useCallback((key: string, change: Partial<BatchItem>) => {
    setItems((current) =>
      current.map((item) => (item.key === key ? { ...item, ...change } : item)),
    );
  }, []);

  const addFiles = useCallback((files: File[]) => {
    setItems((current) => {
      const added = files.map((file) => ({
        key: `file-${nextKey.current++}`,
        file,
        upload: 'ready' as const,
        progress: 0,
      }));
      // By date until the user moves a file; then new files go at the end.
      return reordered.current ? [...current, ...added] : sortByFileDate([...current, ...added]);
    });
  }, []);

  const removeItem = useCallback((key: string) => {
    setItems((current) => current.filter((item) => item.key !== key));
  }, []);

  const moveItem = useCallback((key: string, delta: -1 | 1) => {
    reordered.current = true;
    setItems((current) => {
      const from = current.findIndex((item) => item.key === key);
      const to = from + delta;
      if (from < 0 || to < 0 || to >= current.length) return current;
      const next = [...current];
      [next[from], next[to]] = [next[to], next[from]];
      return next;
    });
  }, []);

  const reset = useCallback(() => {
    setItems([]);
    setJoin(false);
    setPhase('editing');
    setRecordings({});
    setJoinedId(null);
    setJoinedFiles([]);
    setFailure(null);
    reordered.current = false;
    joinedFilesSettled.current = false;
  }, []);

  const importOne = useCallback(
    async (item: BatchItem, index: number, options: BatchOptions) => {
      update(item.key, { upload: 'uploading', progress: 0, error: undefined });
      try {
        const recording = await importAudio(item.file, {
          name: titleFor(options, item.file, index),
          // The file's own date, its last-modified time.
          recordedAt: new Date(item.file.lastModified),
          maxSpeakers: options.maxSpeakers,
          transcriptionLanguage: options.language,
          tags: options.tags,
          onUploadProgress: (progress) => update(item.key, { progress }),
        });
        update(item.key, { upload: 'uploaded', progress: 100, recordingId: recording.id });
        setRecordings((current) => ({ ...current, [recording.id]: recording }));
        onImported?.({ tags: options.tags });
      } catch (error: unknown) {
        if (isLegalAcceptanceRefusal(error)) throw error;
        update(item.key, { upload: 'failed', error: describeFailure(error) });
      }
    },
    [onImported, update],
  );

  const importJoined = useCallback(
    async (batch: BatchItem[], options: BatchOptions) => {
      const keys = batch.map((item) => item.key);
      setItems((current) => current.map((item) => ({ ...item, upload: 'waiting', progress: 0 })));
      try {
        const result = await importJoinedAudio(
          batch.map((item) => item.file),
          {
            name: titleFor(options, batch[0].file, 0),
            maxSpeakers: options.maxSpeakers,
            transcriptionLanguage: options.language,
            tags: options.tags,
            onFileStart: (index) => update(keys[index], { upload: 'uploading' }),
            onFileProgress: (index, progress) =>
              update(keys[index], {
                progress,
                upload: progress >= 100 ? 'uploaded' : 'uploading',
              }),
            onFileFailed: (index, error) =>
              update(keys[index], { upload: 'failed', error: describeFailure(error) }),
          },
        );
        setJoinedId(result.recording.id);
        setJoinedFiles(result.files);
        setRecordings({ [result.recording.id]: result.recording });
        onImported?.({ tags: options.tags });
      } catch (error: unknown) {
        if (isLegalAcceptanceRefusal(error)) throw error;
        setFailure(describeFailure(error));
        setItems((current) =>
          current.map((item) => (item.upload === 'failed' ? item : { ...item, upload: 'failed' })),
        );
      }
    },
    [onImported, update],
  );

  const start = useCallback(
    async (options: BatchOptions) => {
      const batch = items;
      setPhase('uploading');
      setFailure(null);
      try {
        if (join) {
          await importJoined(batch, options);
        } else {
          for (const [index, item] of batch.entries()) {
            await importOne(item, index, options);
          }
        }
      } finally {
        setPhase('done');
      }
    },
    [importJoined, importOne, items, join],
  );

  const retry = useCallback(
    async (key: string, options: BatchOptions) => {
      const index = items.findIndex((item) => item.key === key);
      if (index < 0 || join) return;
      setPhase('uploading');
      try {
        await importOne(items[index], index, options);
      } finally {
        setPhase('done');
      }
    },
    [importOne, items, join],
  );

  // The recordings still on their way, read every few seconds.
  const watching = useMemo(() => {
    const ids = joinedId ? [joinedId] : items.flatMap((item) => item.recordingId ?? []);
    return ids.filter((id) => !isSettled(recordings[id])).join(',');
  }, [items, joinedId, recordings]);

  useEffect(() => {
    if (!watching) return;
    const ids = watching.split(',');
    const read = async () => {
      const fresh = await Promise.all(
        ids.map((id) =>
          getRecording(id).catch((error: unknown) =>
            // Gone meanwhile; anything else is tried again next time.
            getErrorStatus(error) === 404 ? null : undefined,
          ),
        ),
      );
      setRecordings((current) => {
        const next = { ...current };
        ids.forEach((id, i) => {
          if (fresh[i] !== undefined) next[id] = fresh[i];
        });
        return next;
      });
      const joined = joinedId ? fresh[0] : undefined;
      const joining =
        joined?.status === RecordingStatus.QUEUED &&
        joined.processing_step === JOINING_FILES_STEP;
      if (joinedId && joined !== undefined && !joining && !joinedFilesSettled.current) {
        joinedFilesSettled.current = true;
        getImportFiles(joinedId)
          .then(setJoinedFiles)
          .catch(() => {
            joinedFilesSettled.current = false;
          });
      }
    };
    const timer = setInterval(() => void read(), POLL_MS);
    return () => clearInterval(timer);
  }, [joinedId, watching]);

  const problem = useMemo(() => batchProblem(items.map((item) => item.file)), [items]);

  return {
    items,
    join,
    setJoin,
    phase,
    recordings,
    joinedId,
    joinedFiles,
    failure,
    problem,
    addFiles,
    removeItem,
    moveItem,
    reset,
    start,
    retry,
  };
}

export type BatchImport = ReturnType<typeof useBatchImport>;
