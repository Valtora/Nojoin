'use client';

import { AlertCircle, ArrowDown, ArrowUp, CheckCircle, Loader2, RotateCcw, X } from 'lucide-react';

import IconButton from '@/components/ui/IconButton';
import { cn } from '@/lib/cn';
import { formatTimeZoneDayTime } from '@/lib/timezone';

import type { StatusLine } from './batchStatus';
import type { BatchItem } from './useBatchImport';

export const formatFileSize = (bytes: number): string => {
  if (bytes === 0) return '0 Bytes';
  const k = 1024;
  const sizes = ['Bytes', 'KB', 'MB', 'GB'];
  const i = Math.min(Math.floor(Math.log(bytes) / Math.log(k)), sizes.length - 1);
  return `${parseFloat((bytes / Math.pow(k, i)).toFixed(2))} ${sizes[i]}`;
};

const TONE_CLASS: Record<StatusLine['tone'], string> = {
  progress: 'text-contrast-helper',
  done: 'text-status-success-fg',
  error: 'text-danger-text',
  muted: 'text-contrast-helper',
};

const TONE_ICON: Record<StatusLine['tone'], typeof CheckCircle | null> = {
  progress: Loader2,
  done: CheckCircle,
  error: AlertCircle,
  muted: null,
};

interface BatchFileRowProps {
  item: BatchItem;
  index: number;
  count: number;
  timeZone: string;
  /** Before the import starts: the file can be moved or removed. */
  editing: boolean;
  /** What to show under the file's name once the import has started. */
  status: StatusLine | null;
  onMove: (delta: -1 | 1) => void;
  onRemove: () => void;
  /** Send the file again; only for a file imported on its own. */
  onRetry?: () => void;
}

export default function BatchFileRow({
  item,
  index,
  count,
  timeZone,
  editing,
  status,
  onMove,
  onRemove,
  onRetry,
}: BatchFileRowProps) {
  const { file } = item;
  const Icon = status ? TONE_ICON[status.tone] : null;

  return (
    <li className="rounded-lg border border-surface-border p-3">
      <div className="flex flex-wrap items-start gap-x-3 gap-y-1">
        <span
          aria-hidden="true"
          className="mt-0.5 w-5 shrink-0 text-right text-sm tabular-nums text-contrast-helper"
        >
          {index + 1}
        </span>
        <div className="min-w-[9rem] flex-1">
          <p className="truncate text-sm font-medium text-foreground" title={file.name}>
            {file.name}
          </p>
          <p className="text-xs text-contrast-helper">
            {formatFileSize(file.size)} · {formatTimeZoneDayTime(file.lastModified, timeZone)}
          </p>
          {status && (
            <p
              className={cn('mt-1 flex items-start gap-1.5 text-xs', TONE_CLASS[status.tone])}
              aria-live="polite"
            >
              {Icon && (
                <Icon
                  aria-hidden="true"
                  className={cn(
                    'mt-px h-3.5 w-3.5 shrink-0',
                    status.tone === 'progress' && 'animate-spin',
                  )}
                />
              )}
              <span className="min-w-0 break-words">{status.label}</span>
            </p>
          )}
          {item.upload === 'uploading' && (
            <div
              className="mt-2 h-1.5 w-full rounded-full bg-surface-inset"
              role="progressbar"
              aria-label={`Uploading ${file.name}`}
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuenow={item.progress}
            >
              <div
                className="h-1.5 rounded-full bg-action transition-all duration-300"
                style={{ width: `${item.progress}%` }}
              />
            </div>
          )}
        </div>
        <div className="ml-auto flex shrink-0 items-center">
          {editing && (
            <>
              <IconButton
                size="sm"
                aria-label={`Move ${file.name} up`}
                icon={<ArrowUp aria-hidden="true" />}
                disabled={index === 0}
                onClick={() => onMove(-1)}
              />
              <IconButton
                size="sm"
                aria-label={`Move ${file.name} down`}
                icon={<ArrowDown aria-hidden="true" />}
                disabled={index === count - 1}
                onClick={() => onMove(1)}
              />
              <IconButton
                size="sm"
                variant="danger"
                aria-label={`Remove ${file.name}`}
                icon={<X aria-hidden="true" />}
                onClick={onRemove}
              />
            </>
          )}
          {onRetry && (
            <IconButton
              size="sm"
              aria-label={`Try ${file.name} again`}
              icon={<RotateCcw aria-hidden="true" />}
              onClick={onRetry}
            />
          )}
        </div>
      </div>
    </li>
  );
}
