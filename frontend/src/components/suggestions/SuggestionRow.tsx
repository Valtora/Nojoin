"use client";

import { useLayoutEffect, useRef, type KeyboardEvent, type ReactNode } from "react";
import { Pencil, X } from "lucide-react";

import { cn } from "@/lib/cn";
import { isImeComposing } from "@/lib/imeComposition";
import Button from "@/components/ui/Button";
import IconButton from "@/components/ui/IconButton";
import Tooltip from "@/components/ui/Tooltip";
import { TOUCH_TARGET_HEIGHT, TOUCH_TARGET_SQUARE } from "@/components/ui/touchTarget";

export type SuggestionRowBusy = "add" | "dismiss";

interface SuggestionRowProps {
  /** The suggestion's text: its name in bold with quiet metadata, then one line of detail. */
  children: ReactNode;
  /** The fields an edit changes, shown in place of the text while editing. */
  editor: ReactNode;
  editing: boolean;
  /** Shown under the text or the fields, as the reason the last action failed. */
  error?: string | null;
  busy?: SuggestionRowBusy;
  /** Add all is running, which every row waits for. */
  blocked: boolean;
  /** Each control's accessible name, naming the suggestion. */
  labels: { add: string; edit: string; dismiss: string; save: string; cancel: string };
  onAdd: () => void;
  onEdit: () => void;
  onDismiss: () => void;
  onSave: () => void;
  onCancel: () => void;
}

// One height for every action on a fine pointer, so they sit on one line with
// the text; a touch screen gives each the full 44px target (DESIGN.md).
const ICON_ACTION = cn("h-8 w-8", TOUCH_TARGET_SQUARE);

/**
 * One suggestion on the meeting page's Glossary and Tasks tabs: its text on
 * the left and its actions on the same line on the right, a quiet **Add**
 * and **Edit** and **Dismiss** as icons with tooltips. A narrow column wraps
 * the actions under the text rather than squeezing it.
 *
 * **Edit** opens the fields in place and focuses the first, with **Save** and
 * **Cancel**; Enter in a one-line field saves and Escape cancels. Saving keeps
 * the change for **Add** and **Add all**, and focus returns to the row's
 * **Add**; cancelling returns it to **Edit**. A row that shows with its edit
 * already open, as when its tab is opened again, takes no focus. After an Add
 * or a Dismiss the list moves focus to the next row (`useRowFocus`), whose
 * first button is its **Add**.
 */
export default function SuggestionRow({
  children,
  editor,
  editing,
  error,
  busy,
  blocked,
  labels,
  onAdd,
  onEdit,
  onDismiss,
  onSave,
  onCancel,
}: SuggestionRowProps) {
  const addRef = useRef<HTMLButtonElement>(null);
  const editRef = useRef<HTMLButtonElement>(null);
  const editorRef = useRef<HTMLDivElement>(null);
  // Where focus goes once the press just made opens or closes the fields.
  const focusNext = useRef<"fields" | "add" | "edit" | null>(null);

  useLayoutEffect(() => {
    const target = focusNext.current;
    focusNext.current = null;
    if (target === "fields") {
      editorRef.current?.querySelector<HTMLElement>("input, textarea")?.focus();
    } else if (target) {
      (target === "add" ? addRef : editRef).current?.focus();
    }
  }, [editing]);

  const edit = () => {
    focusNext.current = "fields";
    onEdit();
  };
  const save = () => {
    focusNext.current = "add";
    onSave();
  };
  const cancel = () => {
    focusNext.current = "edit";
    onCancel();
  };

  const onEditorKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (isImeComposing(event)) return;
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      cancel();
    } else if (event.key === "Enter" && event.target instanceof HTMLInputElement) {
      event.preventDefault();
      save();
    }
  };

  const message = error && (
    <p role="alert" className="mt-1 text-xs text-danger-text">
      {error}
    </p>
  );

  return (
    <li
      data-suggestion-row
      data-ui-fill="inset"
      data-ui="surface"
      data-ui-surface="inset"
      className="flex flex-wrap items-center gap-x-3 gap-y-2 rounded-surface-subtle bg-surface-inset px-3 py-2"
    >
      {editing ? (
        <>
          <div
            ref={editorRef}
            className="min-w-[min(100%,14rem)] flex-1 space-y-2"
            onKeyDown={onEditorKeyDown}
          >
            {editor}
            {message}
          </div>
          <div className="flex shrink-0 items-center gap-1 self-end">
            <Button
              size="sm"
              aria-label={labels.save}
              onClick={save}
              className={TOUCH_TARGET_HEIGHT}
            >
              Save
            </Button>
            <Button
              variant="ghost"
              size="sm"
              aria-label={labels.cancel}
              onClick={cancel}
              className={TOUCH_TARGET_HEIGHT}
            >
              Cancel
            </Button>
          </div>
        </>
      ) : (
        <>
          <div className="min-w-[min(100%,14rem)] flex-1 break-words">
            {children}
            {message}
          </div>
          <div className="ml-auto flex shrink-0 items-center gap-1">
            <Button
              ref={addRef}
              size="sm"
              loading={busy === "add"}
              disabled={blocked || busy === "dismiss"}
              aria-label={labels.add}
              onClick={onAdd}
              className={TOUCH_TARGET_HEIGHT}
            >
              Add
            </Button>
            <Tooltip content={labels.edit}>
              <IconButton
                ref={editRef}
                size="sm"
                icon={<Pencil aria-hidden="true" />}
                aria-label={labels.edit}
                disabled={blocked || Boolean(busy)}
                onClick={edit}
                className={ICON_ACTION}
              />
            </Tooltip>
            <Tooltip content={labels.dismiss}>
              <IconButton
                size="sm"
                icon={<X aria-hidden="true" />}
                aria-label={labels.dismiss}
                loading={busy === "dismiss"}
                disabled={blocked || busy === "add"}
                onClick={onDismiss}
                className={ICON_ACTION}
              />
            </Tooltip>
          </div>
        </>
      )}
    </li>
  );
}

/** The quiet metadata beside a suggestion's name, as separate short phrases. */
export function SuggestionMeta({ items }: { items: (ReactNode | null | false | undefined)[] }) {
  const shown = items.filter(Boolean);
  if (!shown.length) return null;
  return (
    <span className="text-xs text-contrast-helper">
      {shown.map((item, index) => (
        <span key={index}>
          {index > 0 && (
            <span aria-hidden="true" className="px-1">
              &middot;
            </span>
          )}
          {item}
        </span>
      ))}
    </span>
  );
}
