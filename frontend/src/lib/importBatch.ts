/**
 * Limits and helpers for importing several files as a batch (#993).
 *
 * The limits match `backend/utils/import_batch.py`, and
 * `backend/tests/test_import_batch_limits.py` fails when the two differ. The
 * API layer imports this module, so it imports nothing from `@/lib`.
 */
/** At most this many files in one batch. */
export const MAX_IMPORT_BATCH_FILES = 20;

/** At most this many bytes in one batch, all files together: 5 GB. */
export const MAX_IMPORT_BATCH_BYTES = 5 * 1024 * 1024 * 1024;

/** An import, single or batch, carries at most this many tags. */
export const MAX_IMPORT_TAGS = 20;

/** Each tag at most this long once trimmed. */
export const MAX_IMPORT_TAG_LENGTH = 100;

/** The step a joined import shows until its files are joined. */
export const JOINING_FILES_STEP = "Joining files...";

/** The size of each part an import is sent in. */
export const IMPORT_PART_SIZE = 10 * 1024 * 1024;

/** How many parts a file of `size` bytes is sent in; none for an empty one. */
export const importPartCount = (size: number): number => Math.ceil(size / IMPORT_PART_SIZE);

/** The file's name without its extension. */
export const fileStem = (name: string): string => name.replace(/\.[^/.]+$/, "");

/**
 * Files in the order a batch takes them by default: by date, oldest first,
 * then by name. The date is the file's last-modified time.
 */
export const sortByFileDate = <T extends { file: File }>(items: T[]): T[] =>
  [...items].sort(
    (a, b) =>
      a.file.lastModified - b.file.lastModified ||
      a.file.name.localeCompare(b.file.name),
  );

/** What stops these files being imported together, or null. */
export const batchProblem = (files: File[]): string | null => {
  if (files.length > MAX_IMPORT_BATCH_FILES) {
    return `A batch can hold at most ${MAX_IMPORT_BATCH_FILES} files. Remove ${
      files.length - MAX_IMPORT_BATCH_FILES
    } to continue.`;
  }
  const total = files.reduce((sum, file) => sum + file.size, 0);
  if (total > MAX_IMPORT_BATCH_BYTES) {
    return "These files come to more than 5 GB. Import them in smaller batches.";
  }
  return null;
};
