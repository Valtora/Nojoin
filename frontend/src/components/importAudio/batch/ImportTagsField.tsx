'use client';

import { useEffect, useId, useState } from 'react';
import { Plus, Tag as TagIcon, X } from 'lucide-react';

import Button from '@/components/ui/Button';
import Input from '@/components/ui/Input';
import { ButtonBase } from '@/components/ui/nativeBases';
import { getTags } from '@/lib/api';
import { isImeComposing } from '@/lib/imeComposition';
import { MAX_IMPORT_TAG_LENGTH, MAX_IMPORT_TAGS } from '@/lib/importBatch';

interface ImportTagsFieldProps {
  value: string[];
  onChange: (tags: string[]) => void;
  disabled?: boolean;
}

/**
 * Tags to put on every recording an import makes, by name. The user's tags
 * are offered as they type; a new name creates a tag, as adding one by name
 * does elsewhere.
 */
export default function ImportTagsField({ value, onChange, disabled }: ImportTagsFieldProps) {
  const [draft, setDraft] = useState('');
  const [known, setKnown] = useState<string[]>([]);
  const listId = useId();
  const full = value.length >= MAX_IMPORT_TAGS;

  useEffect(() => {
    let current = true;
    getTags()
      .then((tags) => {
        if (current) setKnown(tags.map((tag) => tag.name));
      })
      // Suggestions only: without them a tag is still typed in full.
      .catch(() => {});
    return () => {
      current = false;
    };
  }, []);

  const add = () => {
    const name = draft.trim();
    if (!name || full) return;
    if (!value.includes(name)) onChange([...value, name]);
    setDraft('');
  };

  return (
    <div className="space-y-2">
      <Input
        label={
          <span className="flex items-center gap-2">
            <TagIcon aria-hidden="true" className="h-4 w-4" />
            Tags
          </span>
        }
        value={draft}
        onChange={(e) => setDraft(e.target.value)}
        onKeyDown={(e) => {
          // Enter or Backspace inside an input method's composition picks or
          // edits a candidate, not a tag.
          if (isImeComposing(e)) return;
          if (e.key === 'Enter' || e.key === ',') {
            e.preventDefault();
            add();
          } else if (e.key === 'Backspace' && draft === '' && value.length > 0) {
            onChange(value.slice(0, -1));
          }
        }}
        // A name typed but not added still counts.
        onBlur={add}
        list={listId}
        maxLength={MAX_IMPORT_TAG_LENGTH}
        placeholder={full ? `At most ${MAX_IMPORT_TAGS} tags` : 'Type a tag and press Enter'}
        disabled={disabled || full}
        hint="Every recording gets these tags."
      />
      <datalist id={listId}>
        {known
          .filter((name) => !value.includes(name))
          .map((name) => (
            <option key={name} value={name} />
          ))}
      </datalist>
      {(value.length > 0 || draft.trim()) && (
        <div className="flex flex-wrap items-center gap-2">
          {value.map((name) => (
            <span
              key={name}
              className="inline-flex max-w-full items-center rounded-pill border border-control-border bg-surface-inset px-3 py-1 text-sm font-medium text-contrast-muted"
            >
              <span className="truncate">{name}</span>
              {!disabled && (
                <ButtonBase
                  onClick={() => onChange(value.filter((tag) => tag !== name))}
                  aria-label={`Remove tag ${name}`}
                  className="ml-2 inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-full hover:bg-surface-inset"
                >
                  <X aria-hidden="true" className="h-3 w-3" />
                </ButtonBase>
              )}
            </span>
          ))}
          {draft.trim() && !full && (
            <Button
              variant="ghost"
              size="sm"
              onClick={add}
              disabled={disabled}
              iconLeft={<Plus aria-hidden="true" className="h-4 w-4" />}
            >
              Add {draft.trim()}
            </Button>
          )}
        </div>
      )}
    </div>
  );
}
