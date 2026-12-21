"use client";

import { useState } from "react";

import { InputBase } from "@/components/ui/nativeBases";
import Button from "@/components/ui/Button";
import Modal from "@/components/ui/Modal";
import { useOnDepsChange } from "@/lib/useOnDepsChange";

import type { SpeakerPanelEntry } from "./_hooks/useSpeakerPanelEntries";

interface BackgroundSpeakersModalProps {
  /** The speaker whose menu opened the dialog, ticked to start with; null while closed. */
  opener: SpeakerPanelEntry | null;
  /** Every speaker still in the transcript, the ones the dialog can move. */
  entries: readonly SpeakerPanelEntry[];
  saving: boolean;
  onClose: () => void;
  /** Moves the ticked speakers; resolves true once they have moved. */
  onConfirm: (entries: SpeakerPanelEntry[]) => Promise<boolean>;
}

/**
 * Moves one or several speakers to the background at once (#1204): a
 * television, a radio or anyone else who was not part of the meeting. Their
 * lines stay in the transcript behind Show background, and Restore brings
 * them back; nothing is deleted.
 */
export default function BackgroundSpeakersModal({
  opener,
  entries,
  saving,
  onClose,
  onConfirm,
}: BackgroundSpeakersModalProps) {
  const [chosen, setChosen] = useState<ReadonlySet<string>>(new Set());
  // Each opening starts from the speaker it was opened on.
  useOnDepsChange([opener?.key], () => {
    setChosen(new Set(opener ? [opener.key] : []));
  });
  const picked = entries.filter((entry) => chosen.has(entry.key));
  const toggle = (key: string) => {
    setChosen((current) => {
      const next = new Set(current);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  return (
    <Modal
      open={opener !== null}
      onClose={onClose}
      title="Move speakers to the background"
      description="Their lines leave the transcript, notes, chat, search and analytics until you restore them. Nothing is deleted."
      size="sm"
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            Cancel
          </Button>
          <Button
            variant="primary"
            loading={saving}
            disabled={picked.length === 0}
            onClick={async () => {
              if (await onConfirm(picked)) onClose();
            }}
          >
            {picked.length > 1 ? `Move ${picked.length} speakers` : "Move to background"}
          </Button>
        </>
      }
    >
      <fieldset className="space-y-1">
        <legend className="sr-only">Speakers to move</legend>
        {entries.map((entry) => (
          <label
            key={entry.key}
            className="flex min-h-10 cursor-pointer items-center gap-3 rounded-md px-2 py-1.5 hover:bg-surface-inset"
          >
            <InputBase
              type="checkbox"
              checked={chosen.has(entry.key)}
              onChange={() => toggle(entry.key)}
              className="h-4 w-4 accent-action"
            />
            <span className="min-w-0 flex-1 truncate text-sm text-foreground">{entry.displayName}</span>
          </label>
        ))}
      </fieldset>
    </Modal>
  );
}
