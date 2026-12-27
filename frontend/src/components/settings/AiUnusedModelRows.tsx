import { useEffect, useRef, useState } from "react";
import { Loader2, Trash2 } from "lucide-react";

import ConfirmationModal from "@/components/ConfirmationModal";
import { loadingButtonProps } from "@/components/ui/loadingButton";
import { ButtonBase } from "@/components/ui/nativeBases";
import type { UnusedModel } from "@/types";
import { MODEL_ICON_BUTTON } from "./AiModelDependencyRow";
import { formatMegabytes } from "./modelSize";
import SettingsRow from "./SettingsRow";
import SettingsStatusBadge from "./SettingsStatusBadge";
import type { UnusedModels } from "./useUnusedModels";

const WHY_UNUSED: Record<UnusedModel["reason"], string> = {
  retired: "Nojoin no longer has this speech engine, so nothing can load it any more.",
  precision: "Nojoin no longer uses these smaller weights, so nothing can load them any more.",
  engine: "Transcription uses another engine.",
  size: "Transcription uses another Whisper size.",
};

/** What deleting it costs later: nothing, or the download if it is chosen again. */
function downloadAgain({ reason, download_bytes }: UnusedModel): string {
  if (reason === "retired" || reason === "precision") return "";
  return download_bytes === null
    ? " Choosing it again downloads it again."
    : ` Choosing it again downloads ${formatMegabytes(download_bytes)}.`;
}

interface UnusedModelRowProps {
  model: UnusedModel;
  /** Its own deletion is running. */
  busy: boolean;
  /** Why no model may be deleted right now, if something holds it. */
  held?: string;
  onDelete: (model: UnusedModel, button: HTMLButtonElement) => void;
}

function UnusedModelRow({ model, busy, held, onDelete }: UnusedModelRowProps) {
  return (
    <SettingsRow
      label={model.label}
      badge={<SettingsStatusBadge>Unused</SettingsStatusBadge>}
      description={
        <>
          <span className="block">On disk: {formatMegabytes(model.size_bytes)}.</span>
          <span className="block">{WHY_UNUSED[model.reason]}{downloadAgain(model)}</span>
        </>
      }
      controlClassName="@min-[26rem]:min-w-0"
    >
      <div className="flex @min-[26rem]:justify-end">
        <ButtonBase
          data-ui-fill="card"
          data-ui-hover="inset"
          data-ui-active="inset"
          data-ui-border="full"
          chrome="action"
          type="button"
          {...loadingButtonProps(busy, held !== undefined, (event) => onDelete(model, event.currentTarget))}
          title={held ?? "Delete this model"}
          aria-label={`Delete ${model.label}`}
          className={MODEL_ICON_BUTTON}
        >
          {busy ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
            : <Trash2 className="h-4 w-4" aria-hidden="true" />}
        </ButtonBase>
      </div>
    </SettingsRow>
  );
}

interface AiUnusedModelRowsProps extends UnusedModels {
  preparationRunning: boolean;
}

/** The models left on disk that nothing loads: a row each, with its size and Delete. */
export default function AiUnusedModelRows({
  unusedModels,
  deletingUnused,
  deleteUnused,
  preparationRunning,
}: AiUnusedModelRowsProps) {
  const [asked, setAsked] = useState<UnusedModel | null>(null);
  const [confirming, setConfirming] = useState(false);
  const opener = useRef<HTMLButtonElement | null>(null);
  const confirmed = useRef(false);
  // Where the deleted row was in the card, until the deletion has finished.
  const place = useRef<{ card: HTMLElement; buttonsAfter: number } | null>(null);
  const returnFocus = useRef<HTMLElement | null>(null);
  const held = preparationRunning ? "Models are being prepared"
    : deletingUnused !== null ? "Another model is being deleted" : undefined;

  const ask = (model: UnusedModel, button: HTMLButtonElement) => {
    opener.current = button;
    confirmed.current = false;
    returnFocus.current = null;
    setAsked(model);
    setConfirming(true);
  };

  const confirm = () => {
    // Delete stays clickable while the dialog fades out, which can outlast the
    // deletion itself. One confirmation deletes once.
    const card = opener.current?.closest("section");
    if (!asked || !card || confirmed.current) return;
    confirmed.current = true;
    const buttons = Array.from(card.querySelectorAll("button"));
    place.current = {
      card,
      buttonsAfter: buttons.length - 1 - buttons.findIndex((button) => button === opener.current),
    };
    void deleteUnused(asked);
  };

  // A deleted row takes its button along, and the others are disabled until the
  // deletion has finished. Focus then goes to the next one, or the last.
  useEffect(() => {
    const left = place.current;
    if (deletingUnused !== null || !left) return;
    place.current = null;
    if (opener.current?.isConnected) return;
    const buttons = left.card.querySelectorAll<HTMLElement>("button:enabled");
    const next = buttons[buttons.length - Math.max(left.buttonsAfter, 1)] ?? null;
    // The dialog may still be closing, and moves focus itself once it has gone.
    returnFocus.current = next;
    if (document.activeElement === document.body) next?.focus();
  }, [deletingUnused]);

  return (
    <>
      {unusedModels.map((model) => (
        <UnusedModelRow
          key={model.id}
          model={model}
          busy={deletingUnused === model.id}
          held={held}
          onDelete={ask}
        />
      ))}
      <ConfirmationModal
        isOpen={confirming}
        onClose={() => setConfirming(false)}
        onConfirm={confirm}
        title={`Delete ${asked?.label ?? "model"}?`}
        message={asked
          ? `This frees ${formatMegabytes(asked.size_bytes)} on the server. ${WHY_UNUSED[asked.reason]}${downloadAgain(asked)}`
          : ""}
        confirmText="Delete"
        isDangerous
        returnFocus={returnFocus}
      />
    </>
  );
}
