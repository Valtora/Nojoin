import { fileStem } from '@/lib/importBatch';
import { formatTimeZoneDate } from '@/lib/timezone';

/**
 * The title `pattern` gives the file at `index` (from 0): `{file}` is its
 * name without the extension, `{n}` its place in the batch from 1 and
 * `{date}` its date, YYYY-MM-DD in `timeZone`. Empty when the pattern is.
 */
export const applyTitlePattern = (
  pattern: string,
  file: File,
  index: number,
  timeZone: string,
): string =>
  pattern
    .trim()
    .replaceAll('{file}', fileStem(file.name))
    .replaceAll('{n}', String(index + 1))
    .replaceAll('{date}', formatTimeZoneDate(file.lastModified, timeZone, 'yyyy-MM-dd'));
