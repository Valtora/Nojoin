'use client';

import { useId, useRef } from 'react';
import { AlertCircle, FileText, Layers, Plus } from 'lucide-react';

import RecordingLanguageField from '@/components/RecordingLanguageField';
import SpeakerCapField from '@/components/SpeakerCapField';
import Button from '@/components/ui/Button';
import Input from '@/components/ui/Input';
import { InputBase } from '@/components/ui/nativeBases';
import { Switch } from '@/components/ui/Switch';
import { cn } from '@/lib/cn';

import BatchFileRow, { formatFileSize } from './BatchFileRow';
import { joinedFileLine, recordingStatusLine, type StatusLine } from './batchStatus';
import ImportTagsField from './ImportTagsField';
import { applyTitlePattern } from './titlePattern';
import type { BatchImport, BatchItem } from './useBatchImport';

interface BatchImportPanelProps {
  batch: BatchImport;
  title: string;
  onTitleChange: (title: string) => void;
  tags: string[];
  onTagsChange: (tags: string[]) => void;
  language: string | null;
  onLanguageChange: (language: string | null) => void;
  maxSpeakers: number | null;
  onMaxSpeakersChange: (maxSpeakers: number | null) => void;
  timeZone: string;
  /** The formats the file picker offers. */
  accept: string;
  onAddFiles: (files: File[]) => void;
  onRemove: (key: string) => void;
  onRetry: (key: string) => void;
}

const uploadLine = (item: BatchItem, joined: boolean): StatusLine | null => {
  switch (item.upload) {
    case 'ready':
    case 'waiting':
      return { label: 'Waiting', tone: 'muted' };
    case 'uploading':
      return { label: `Uploading ${item.progress}%`, tone: 'progress' };
    case 'failed':
      return {
        label: joined
          ? `Not uploaded, so it is left out. ${item.error ?? ''}`.trim()
          : (item.error ?? 'Upload failed.'),
        tone: 'error',
      };
    default:
      return null;
  }
};

/** The Import Audio dialog's body for two files or more (#993). */
export default function BatchImportPanel({
  batch,
  title,
  onTitleChange,
  tags,
  onTagsChange,
  language,
  onLanguageChange,
  maxSpeakers,
  onMaxSpeakersChange,
  timeZone,
  accept,
  onAddFiles,
  onRemove,
  onRetry,
}: BatchImportPanelProps) {
  const fileInputRef = useRef<HTMLInputElement>(null);
  const joinLabelId = useId();
  const joinHintId = useId();
  const { items, join, phase } = batch;
  const editing = phase === 'editing';
  const total = items.reduce((sum, item) => sum + item.file.size, 0);
  const joinedRecording = batch.joinedId ? batch.recordings[batch.joinedId] : undefined;

  const statusFor = (item: BatchItem, index: number): StatusLine | null => {
    if (editing) return null;
    if (item.upload !== 'uploaded') return uploadLine(item, join);
    if (join) {
      const file = batch.joinedFiles[index];
      return (file && joinedFileLine(file)) ?? { label: 'Uploaded', tone: 'done' };
    }
    return recordingStatusLine(item.recordingId ? batch.recordings[item.recordingId] : undefined);
  };

  const preview = items[0] ? applyTitlePattern(title, items[0].file, 0, timeZone) : '';

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-sm font-medium text-foreground">
          {items.length} files, {formatFileSize(total)}
        </p>
        {editing && (
          <>
            <InputBase
              ref={fileInputRef}
              type="file"
              multiple
              accept={accept}
              className="hidden"
              aria-label="Add files"
              onChange={(e) => {
                onAddFiles(Array.from(e.target.files ?? []));
                e.target.value = '';
              }}
            />
            <Button
              variant="ghost"
              size="sm"
              onClick={() => fileInputRef.current?.click()}
              iconLeft={<Plus aria-hidden="true" className="h-4 w-4" />}
            >
              Add files
            </Button>
          </>
        )}
      </div>

      {batch.problem && editing && (
        <p className="flex items-start gap-2 rounded-lg bg-status-danger-bg p-3 text-sm text-status-danger-fg">
          <AlertCircle aria-hidden="true" className="mt-0.5 h-4 w-4 shrink-0" />
          {batch.problem}
        </p>
      )}

      <div className="flex items-start justify-between gap-4 rounded-lg border border-surface-border p-3">
        <div className="min-w-0">
          <p id={joinLabelId} className="flex items-center gap-2 text-sm font-medium text-foreground">
            <Layers aria-hidden="true" className="h-4 w-4 shrink-0" />
            Join into one recording
          </p>
          <p id={joinHintId} className="mt-1 text-xs text-contrast-helper">
            {join
              ? 'The files are joined in the order below, with a note where each one begins.'
              : 'Each file becomes its own recording.'}
          </p>
        </div>
        <Switch
          checked={join}
          onCheckedChange={batch.setJoin}
          disabled={!editing}
          aria-labelledby={joinLabelId}
          aria-describedby={joinHintId}
        />
      </div>

      {join && batch.joinedId && (
        <div className="rounded-lg bg-surface-inset p-3 text-sm">
          <p className="font-medium text-foreground">
            {joinedRecording?.name ?? 'Joined recording'}
          </p>
          <p
            className={cn(
              'mt-1 text-xs',
              recordingStatusLine(joinedRecording).tone === 'error'
                ? 'text-danger-text'
                : 'text-contrast-helper',
            )}
            aria-live="polite"
          >
            {recordingStatusLine(joinedRecording).label}
          </p>
        </div>
      )}

      {batch.failure && (
        <p className="flex items-start gap-2 rounded-lg bg-status-danger-bg p-3 text-sm text-status-danger-fg">
          <AlertCircle aria-hidden="true" className="mt-0.5 h-4 w-4 shrink-0" />
          {batch.failure}
        </p>
      )}

      <ol className="space-y-2" aria-label="Files to import">
        {items.map((item, index) => (
          <BatchFileRow
            key={item.key}
            item={item}
            index={index}
            count={items.length}
            timeZone={timeZone}
            editing={editing}
            status={statusFor(item, index)}
            onMove={(delta) => batch.moveItem(item.key, delta)}
            onRemove={() => onRemove(item.key)}
            onRetry={
              !join && phase === 'done' && item.upload === 'failed'
                ? () => onRetry(item.key)
                : undefined
            }
          />
        ))}
      </ol>

      {editing && (
        <div className="space-y-4 border-t border-surface-divider pt-2">
          <h3 className="text-sm font-medium text-contrast-muted">Optional Details</h3>
          <Input
            type="text"
            label={
              <span className="flex items-center gap-2">
                <FileText aria-hidden="true" className="h-4 w-4" />
                {join ? 'Meeting Name' : 'Meeting Names'}
              </span>
            }
            value={title}
            onChange={(e) => onTitleChange(e.target.value)}
            placeholder={join ? 'Named after the first file' : 'Each named after its file'}
            hint={
              join ? (
                <>
                  Use {'{file}'} and {'{date}'} for the first file&apos;s name and date.
                  {preview ? ` Named: ${preview}` : ''}
                </>
              ) : (
                <>
                  Use {'{file}'}, {'{n}'} and {'{date}'} for each file&apos;s name, place and
                  date.{preview ? ` First: ${preview}` : ''}
                </>
              )
            }
          />
          <ImportTagsField value={tags} onChange={onTagsChange} />
          <p className="text-xs text-contrast-helper">
            {join
              ? 'The recording is dated by the earliest file.'
              : 'Each recording is dated by its file.'}
          </p>
          <RecordingLanguageField
            value={language}
            onChange={onLanguageChange}
            idPrefix="import-language"
          />
          <SpeakerCapField
            value={maxSpeakers}
            onCommit={onMaxSpeakersChange}
            idPrefix="import-speaker-cap"
          />
        </div>
      )}
    </div>
  );
}
