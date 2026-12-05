'use client';

import { ButtonBase, InputBase } from '@/components/ui/nativeBases';
import { useState, useRef, useCallback, useEffect } from 'react';
import { useHydrated } from '@/lib/useHydrated';
import { Upload, FileAudio, CheckCircle, Calendar, FileText } from 'lucide-react';
import Button from '@/components/ui/Button';
import Input from '@/components/ui/Input';
import Modal from '@/components/ui/Modal';
import ModernDatePicker from '@/components/ui/ModernDatePicker';
import { importAudio, getSupportedAudioFormats } from '@/lib/api';
import { getErrorDetail } from '@/lib/errors';
import { isLegalAcceptanceRefusal, legalRefusalMessage } from '@/lib/legalAcceptance';
import SpeakerCapField from '@/components/SpeakerCapField';
import RecordingLanguageField from '@/components/RecordingLanguageField';
import BatchImportPanel from '@/components/importAudio/batch/BatchImportPanel';
import ImportTagsField from '@/components/importAudio/batch/ImportTagsField';
import { applyTitlePattern } from '@/components/importAudio/batch/titlePattern';
import {
  type ImportedAudio,
  useBatchImport,
} from '@/components/importAudio/batch/useBatchImport';
import { fileStem } from '@/lib/importBatch';
import { useNotificationStore } from '@/lib/notificationStore';
import { fromTimeZoneDate, toTimeZoneDate } from '@/lib/timezone';
import { useUserTimeZone } from '@/lib/useUserTimeZone';

interface ImportAudioModalProps {
  isOpen: boolean;
  onClose: () => void;
  onSuccess?: (imported: ImportedAudio) => void;
}

type UploadState = 'idle' | 'uploading' | 'success' | 'error';

// A file's last-modified time. A browser that does not know it gives the time
// the file was read, so only a file stamped with the epoch has none to use.
const fileDate = (file: File): Date | null =>
  file.lastModified > 0 ? new Date(file.lastModified) : null;

const formatFileSize = (bytes: number): string => {
  if (bytes === 0) return '0 Bytes';
  const k = 1024;
  const sizes = ['Bytes', 'KB', 'MB', 'GB'];
  const i = Math.floor(Math.log(bytes) / Math.log(k));
  return parseFloat((bytes / Math.pow(k, i)).toFixed(2)) + ' ' + sizes[i];
};

const getFileExtension = (filename: string): string => {
  const lastDot = filename.lastIndexOf('.');
  return lastDot !== -1 ? filename.substring(lastDot).toLowerCase() : '';
};

export default function ImportAudioModal({ isOpen, onClose, onSuccess }: ImportAudioModalProps) {
  const mounted = useHydrated();
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [meetingName, setMeetingName] = useState('');
  // Whether the user typed the name. Only a typed name is sent, as the user's
  // choice that the AI title must not replace (issue #837). The file's name,
  // filled in until then, is what the server names the recording without one.
  const [meetingNameTyped, setMeetingNameTyped] = useState(false);
  // The file's own date, its last-modified time, as a batch dates each file,
  // until the user picks another.
  const [recordedAt, setRecordedAt] = useState<Date | null>(null);
  const [recordedAtChosen, setRecordedAtChosen] = useState(false);
  const timeZone = useUserTimeZone();
  // null means auto-detect, the default.
  const [maxSpeakers, setMaxSpeakers] = useState<number | null>(null);
  const [language, setLanguage] = useState<string | null>(null);
  const [tags, setTags] = useState<string[]>([]);
  const [uploadState, setUploadState] = useState<UploadState>('idle');
  const [uploadProgress, setUploadProgress] = useState(0);
  const [isDragging, setIsDragging] = useState(false);
  const { addNotification } = useNotificationStore();
  // Two files or more are a batch (#993): the batch view takes the dialog.
  const batch = useBatchImport(onSuccess);
  const batchActive = batch.items.length > 0;
  const [batchTitle, setBatchTitle] = useState('');
  const uploading = uploadState === 'uploading' || batch.phase === 'uploading';

  const fileInputRef = useRef<HTMLInputElement>(null);
  const addFilesInputRef = useRef<HTMLInputElement>(null);
  const dropZoneRef = useRef<HTMLDivElement>(null);
  const autoClose = useRef<{ timer: ReturnType<typeof setTimeout>; run: () => void } | null>(null);

  // A dialog unmounted while its success auto-close waits runs it at once, so
  // the caller still hears of the import and the close, and no timer outlives
  // the dialog.
  useEffect(
    () => () => {
      const pending = autoClose.current;
      if (!pending) return;
      clearTimeout(pending.timer);
      pending.run();
    },
    [],
  );

  const supportedFormats = getSupportedAudioFormats();

  const resetBatch = batch.reset;
  const resetState = useCallback(() => {
    setSelectedFile(null);
    setMeetingName('');
    setMeetingNameTyped(false);
    setRecordedAt(null);
    setRecordedAtChosen(false);
    setMaxSpeakers(null);
    setLanguage(null);
    setTags([]);
    setUploadState('idle');
    setUploadProgress(0);
    setIsDragging(false);
    setBatchTitle('');
    resetBatch();
  }, [resetBatch]);

  // A page closed or reloaded mid-upload cannot finish the import, and the
  // parts already sent wait in the list for the user to discard them (issue
  // #569), so the browser asks first.
  useEffect(() => {
    if (!uploading) return;
    const warnBeforeUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      // Older browsers show the prompt only when this is set.
      event.returnValue = '';
    };
    window.addEventListener('beforeunload', warnBeforeUnload);
    return () => window.removeEventListener('beforeunload', warnBeforeUnload);
  }, [uploading]);

  const handleClose = useCallback(() => {
    if (uploading) return;
    resetState();
    onClose();
  }, [uploading, resetState, onClose]);

  const validateFile = (file: File): string | null => {
    const extension = getFileExtension(file.name);
    if (!supportedFormats.includes(extension)) {
      return `Unsupported format "${extension}". Supported: ${supportedFormats.join(', ')}`;
    }
    if (file.size === 0) {
      return `${file.name} is empty.`;
    }
    return null;
  };

  // Files chosen or dropped. One replaces the file chosen, as before; several,
  // or more added to the one chosen, become a batch, as do files added to it.
  const handleFilesSelect = (picked: File[], append = false) => {
    const accepted = picked.filter((file) => {
      const error = validateFile(file);
      if (error) {
        addNotification({
          type: 'error',
          message: picked.length > 1 ? `${file.name}: ${error}` : error,
        });
      }
      return !error;
    });
    if (accepted.length === 0) return;
    if (batchActive) {
      batch.addFiles(accepted);
      return;
    }
    const all = append && selectedFile ? [selectedFile, ...accepted] : accepted;
    if (all.length === 1) {
      handleFileSelect(all[0]);
      return;
    }
    batch.addFiles(all);
    setBatchTitle(meetingNameTyped ? meetingName.trim() : '');
    setSelectedFile(null);
    if (fileInputRef.current) {
      fileInputRef.current.value = '';
    }
  };

  // A batch down to one file goes back to the single view.
  const handleBatchRemove = (key: string) => {
    const remaining = batch.items.filter((item) => item.key !== key);
    if (remaining.length !== 1) {
      batch.removeItem(key);
      return;
    }
    // The batch's name field is the one last typed in, so it names the file
    // left, with any {file} or {date} filled in for it; left empty, the file
    // names it. The date is the file's, as the batch had it.
    const { file } = remaining[0];
    const typed = applyTitlePattern(batchTitle, file, 0, timeZone).trim();
    batch.reset();
    setSelectedFile(file);
    setUploadState('idle');
    setMeetingName(typed || fileStem(file.name));
    setMeetingNameTyped(typed !== '');
    setRecordedAt(fileDate(file));
    setRecordedAtChosen(false);
  };

  const refusedForTerms = (error: unknown): boolean => {
    if (!isLegalAcceptanceRefusal(error)) return false;
    // Refused until the terms of use are accepted (#1004): the notice takes
    // the page, and the dialog is not there to come back to.
    const message = legalRefusalMessage('import');
    if (message) {
      addNotification({ type: 'error', message });
    }
    resetState();
    onClose();
    return true;
  };

  const batchOptions = () => ({
    title: batchTitle,
    tags,
    maxSpeakers,
    language,
    timeZone,
  });

  const handleBatchImport = async () => {
    try {
      await batch.start(batchOptions());
    } catch (error: unknown) {
      if (!refusedForTerms(error)) throw error;
    }
  };

  const handleBatchRetry = async (key: string) => {
    try {
      await batch.retry(key, batchOptions());
    } catch (error: unknown) {
      if (!refusedForTerms(error)) throw error;
    }
  };

  const handleFileSelect = (file: File) => {
    const error = validateFile(file);
    if (error) {
      addNotification({ type: 'error', message: error });
      setUploadState('idle');
      return;
    }

    setSelectedFile(file);
    setUploadState('idle');

    // Fill in the file's name (without extension) and date until the user
    // types or picks their own.
    if (!meetingNameTyped) {
      setMeetingName(fileStem(file.name));
    }
    if (!recordedAtChosen) {
      setRecordedAt(fileDate(file));
    }
  };

  const handleDragEnter = (e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    setIsDragging(true);
  };

  const handleDragLeave = (e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    if (e.currentTarget === dropZoneRef.current) {
      setIsDragging(false);
    }
  };

  const handleDragOver = (e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
  };

  const handleDrop = (e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    setIsDragging(false);

    if (batch.phase !== 'editing') return;
    handleFilesSelect(Array.from(e.dataTransfer.files));
  };

  const handleFileInputChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    handleFilesSelect(Array.from(e.target.files ?? []));
  };

  const handleImport = async () => {
    if (!selectedFile) return;

    setUploadState('uploading');
    setUploadProgress(0);

    try {
      await importAudio(selectedFile, {
        name: meetingNameTyped ? meetingName.trim() : undefined,
        recordedAt: recordedAt || undefined,
        maxSpeakers,
        transcriptionLanguage: language,
        tags,
        onUploadProgress: setUploadProgress,
      });

      setUploadState('success');

      // Auto-close after success
      const run = () => {
        autoClose.current = null;
        onSuccess?.({ tags });
        handleClose();
      };
      autoClose.current = { timer: setTimeout(run, 1500), run };
    } catch (error: unknown) {
      setUploadState('idle');
      // Not handleClose: this render's copy still sees the upload running.
      if (refusedForTerms(error)) return;
      if (error && typeof error === 'object' && 'response' in error) {
        // The detail can be a list (a 422) or a coded object as well as text,
        // and the toast renders only text (#1008).
        addNotification({
          type: 'error',
          message: getErrorDetail(error) ?? 'Upload failed. Please try again.',
        });
      } else {
        addNotification({
          type: 'error',
          message: 'Upload failed. Please check your connection and try again.',
        });
      }
    }
  };

  const handleRemoveFile = () => {
    setSelectedFile(null);
    setUploadState('idle');
    if (fileInputRef.current) {
      fileInputRef.current.value = '';
    }
  };

  if (!mounted) return null;

  return (
    <Modal
      open={isOpen}
      onClose={handleClose}
      // An upload in flight cannot be cancelled, so the dialog stops accepting
      // a dismissal until it resolves.
      dismissible={!uploading}
      size="md"
      title="Import Audio"
      className="max-h-[calc(100dvh-2rem)]"
      footer={
        batchActive ? (
          batch.phase === 'done' ? (
            <Button variant="primary" onClick={handleClose}>
              Done
            </Button>
          ) : (
            <>
              <Button variant="ghost" onClick={handleClose} disabled={uploading}>
                Cancel
              </Button>
              <Button
                variant="primary"
                onClick={handleBatchImport}
                disabled={uploading || batch.problem !== null}
                loading={uploading}
                iconLeft={<Upload aria-hidden="true" className="w-4 h-4" />}
              >
                {uploading
                  ? 'Uploading...'
                  : batch.join
                    ? `Join ${batch.items.length} Files`
                    : `Import ${batch.items.length} Files`}
              </Button>
            </>
          )
        ) : (
        <>
          <Button
            variant="ghost"
            onClick={handleClose}
            disabled={uploadState === 'uploading'}
          >
            Cancel
          </Button>
          <Button
            variant="primary"
            onClick={handleImport}
            disabled={!selectedFile || uploadState === 'uploading' || uploadState === 'success'}
            loading={uploadState === 'uploading'}
            iconLeft={<Upload aria-hidden="true" className="w-4 h-4" />}
          >
            {uploadState === 'uploading' ? 'Uploading...' : 'Import Audio'}
          </Button>
        </>
        )
      }
    >
      {batchActive ? (
        <div onDragOver={handleDragOver} onDrop={handleDrop}>
          <BatchImportPanel
            batch={batch}
            title={batchTitle}
            onTitleChange={setBatchTitle}
            tags={tags}
            onTagsChange={setTags}
            language={language}
            onLanguageChange={setLanguage}
            maxSpeakers={maxSpeakers}
            onMaxSpeakersChange={setMaxSpeakers}
            timeZone={timeZone}
            accept={supportedFormats.join(',')}
            onAddFiles={handleFilesSelect}
            onRemove={handleBatchRemove}
            onRetry={(key) => void handleBatchRetry(key)}
          />
        </div>
      ) : (
      <div className="space-y-6">
        {/* Drop Zone */}
        <div
          ref={dropZoneRef}
          onClick={() => uploadState !== 'uploading' && fileInputRef.current?.click()}
          onDragEnter={handleDragEnter}
          onDragLeave={handleDragLeave}
          onDragOver={handleDragOver}
          onDrop={handleDrop}
          className={`
              relative cursor-pointer rounded-lg border-2 border-dashed p-8 text-center transition-colors
              ${isDragging
              ? 'border-action bg-action-tint'
              : selectedFile
                ? 'border-status-success-border bg-status-success-bg'
                : 'border-control-border hover:border-action-border'
            }
              ${uploadState === 'uploading' ? 'pointer-events-none opacity-75' : ''}
            `}
        >
          <InputBase
            ref={fileInputRef}
            type="file"
            multiple
            accept={supportedFormats.join(',')}
            onChange={handleFileInputChange}
            className="hidden"
          />
          <InputBase
            ref={addFilesInputRef}
            type="file"
            multiple
            accept={supportedFormats.join(',')}
            onChange={(e) => {
              handleFilesSelect(Array.from(e.target.files ?? []), true);
              e.target.value = '';
            }}
            onClick={(e) => e.stopPropagation()}
            className="hidden"
            aria-label="Add more files"
          />

          {selectedFile ? (
            <div className="space-y-2">
              <FileAudio aria-hidden="true" className="mx-auto h-12 w-12 text-status-success-fg" />
              <p className="mx-auto max-w-xs truncate font-medium text-foreground">
                {selectedFile.name}
              </p>
              <p className="text-sm text-contrast-helper">
                {formatFileSize(selectedFile.size)}
              </p>
              {uploadState !== 'uploading' && (
                <div className="flex flex-wrap items-center justify-center gap-x-4 gap-y-1">
                  <ButtonBase
                    onClick={(e) => { e.stopPropagation(); addFilesInputRef.current?.click(); }}
                    className="text-sm text-action-text underline"
                  >
                    Add more files
                  </ButtonBase>
                  <ButtonBase
                    onClick={(e) => { e.stopPropagation(); handleRemoveFile(); }}
                    className="text-sm text-danger-text underline hover:text-danger-text-hover"
                  >
                    Remove
                  </ButtonBase>
                </div>
              )}
            </div>
          ) : (
            <div className="space-y-2">
              <Upload aria-hidden="true" className="mx-auto h-12 w-12 text-contrast-icon-muted" />
              <p className="text-contrast-helper">
                <span className="font-medium text-action-text">Click to browse</span> or drag and drop
              </p>
              <p className="text-xs text-contrast-helper">
                Choose several files to import them together.
              </p>
              <p className="text-xs text-contrast-helper">
                {supportedFormats.map(f => f.toUpperCase().replace('.', '')).join(', ')}
              </p>
            </div>
          )}
        </div>

        {/* Upload Progress */}
        {uploadState === 'uploading' && (
          <div className="space-y-2">
            <div className="flex items-center justify-between text-sm">
              <span className="text-contrast-helper">Uploading...</span>
              <span className="font-medium text-foreground">{uploadProgress}%</span>
            </div>
            <div className="h-2 w-full rounded-full bg-surface-inset">
              <div
                className="h-2 rounded-full bg-action transition-all duration-300"
                style={{ width: `${uploadProgress}%` }}
              />
            </div>
          </div>
        )}

        {/* Success Message */}
        {uploadState === 'success' && (
          <div className="flex items-center gap-2 rounded-lg bg-status-success-bg p-3 text-status-success-fg">
            <CheckCircle aria-hidden="true" className="h-5 w-5 shrink-0" />
            <span>Audio imported successfully! Processing will begin shortly.</span>
          </div>
        )}

        {/* Optional Metadata */}
        {selectedFile && uploadState !== 'success' && (
          <div className="space-y-4 border-t border-surface-divider pt-2">
            <h3 className="text-sm font-medium text-contrast-muted">
              Optional Details
            </h3>

            {/* Meeting Name */}
            <Input
              type="text"
              label={
                <span className="flex items-center gap-2">
                  <FileText aria-hidden="true" className="w-4 h-4" />
                  Meeting Name
                </span>
              }
              value={meetingName}
              onChange={(e) => {
                setMeetingName(e.target.value);
                // Emptying the field hands the name back to the file.
                setMeetingNameTyped(e.target.value.trim() !== '');
              }}
              placeholder="Enter a custom name..."
              disabled={uploadState === 'uploading'}
            />

            {/* Recording Date */}
            <div>
              <label className="mb-1 flex items-center gap-2 text-sm text-contrast-helper">
                <Calendar aria-hidden="true" className="w-4 h-4" />
                Recording Date (optional)
              </label>
              <div className="w-full">
                {/* The picker works in the browser's zone, so its wall clock is
                    converted to and from the time-zone setting. */}
                <ModernDatePicker
                  selected={recordedAt ? toTimeZoneDate(recordedAt, timeZone) : null}
                  onChange={(date) => {
                    setRecordedAt(date ? fromTimeZoneDate(date, timeZone) : null);
                    setRecordedAtChosen(date !== null);
                  }}
                  showTimeSelect
                  dateFormat="MMMM d, yyyy h:mm aa"
                  placeholderText="Select date and time"
                  disabled={uploadState === 'uploading'}
                />
              </div>
              <p className="mt-1 text-xs text-contrast-helper">
                In {timeZone}. It starts at the file&apos;s date, its last-modified time.
              </p>
            </div>

            <ImportTagsField
              value={tags}
              onChange={setTags}
              disabled={uploadState === 'uploading'}
            />

            <RecordingLanguageField
              value={language}
              onChange={setLanguage}
              disabled={uploadState === 'uploading'}
              idPrefix="import-language"
            />

            <SpeakerCapField
              value={maxSpeakers}
              onCommit={setMaxSpeakers}
              disabled={uploadState === 'uploading'}
              idPrefix="import-speaker-cap"
            />
          </div>
        )}
      </div>
      )}
    </Modal>
  );
}
