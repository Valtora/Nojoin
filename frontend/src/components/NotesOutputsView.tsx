"use client";

import { memo, useCallback, useEffect, useRef, useState, type KeyboardEvent } from "react";
import NotesView, { type NotesViewProps } from "./NotesView";
import NotesTemplatePicker from "./NotesTemplatePicker";
import GlossaryOutputView from "./GlossaryOutputView";
import ConfirmationModal from "./ConfirmationModal";
import Button from "./ui/Button";
import { ButtonBase } from "./ui/nativeBases";
import { exportContent, getNotes, listNotesOutputs, notesConflictOf, type NotesTemplate } from "@/lib/api";
import { notesOutputActions } from "./recordings/_hooks/useRecordingActions";
import { DEMO_MODE } from "@/lib/demo";
import { getErrorMessage } from "@/lib/errors";
import type { NotesConflictChoice, NotesSaveOutcome } from "@/lib/notesSave";
import type { NotesOutput } from "@/types";
import { useStableCallback } from "./transcript/_hooks/useStableCallback";

const OutputTab = memo(function OutputTab({ id, label, selected, onSelect }: {
  id: number | null; label: string; selected: boolean; onSelect: (id: number | null) => void;
}) {
  return <ButtonBase role="tab" id={`notes-output-${id ?? "primary"}`} aria-controls="notes-output-panel"
    aria-selected={selected} tabIndex={selected ? 0 : -1} onClick={() => onSelect(id)}
    className="rounded px-3 py-2 text-sm text-foreground aria-selected:bg-surface-inset">{label}</ButtonBase>;
});

interface SaveConflict {
  id: number;
  notes: string;
  revision: string;
  resolve: (choice: NotesConflictChoice) => void;
}

interface SetSaveQueue {
  chain: Promise<unknown>;
  queued: number;
  ownRevision: string | undefined;
}

/** Polls and editor state belong to this meeting, away from recording rows and transcript lines. */
export default function NotesOutputsView(props: NotesViewProps & { onPrimarySelected?: (primary: boolean) => void }) {
  const [outputs, setOutputs] = useState<NotesOutput[]>([]);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [conflict, setConflict] = useState<SaveConflict | null>(null);
  const [primaryTemplateId, setPrimaryTemplateId] = useState<number | null>(null);
  const { recordingId, onPrimarySelected, notes: primaryNotes } = props;
  const actions = notesOutputActions;
  const selected = outputs.find((output) => output.id === selectedId);
  const canWrite = props.canGenerate !== false && !props.readOnly && !DEMO_MODE;
  const mutation = useRef(0);
  const loadRequest = useRef(0);
  const saveQueues = useRef(new Map<number, SetSaveQueue>());
  const flushEditor = useRef<(() => boolean | Promise<boolean>) | null>(null);
  const registerFlush = useCallback((flush: (() => boolean | Promise<boolean>) | null) => { flushEditor.current = flush; }, []);
  const primarySelected = !selected;
  const hasPrimaryNotes = Boolean(primaryNotes);
  useEffect(() => { onPrimarySelected?.(primarySelected); }, [onPrimarySelected, primarySelected]);

  const adoptOutput = useCallback((output: NotesOutput) => {
    mutation.current += 1;
    setOutputs((previous) => [...previous.filter((item) => item.id !== output.id), output].sort((a, b) => a.id - b.id));
  }, []);

  const load = useCallback(async () => {
    if (DEMO_MODE) return;
    const version = mutation.current;
    const request = ++loadRequest.current;
    try {
      const fresh = await listNotesOutputs(recordingId);
      // A read begun before a save, generation or cancellation cannot replace its answer.
      if (mutation.current !== version || request !== loadRequest.current) return;
      setOutputs((previous) => {
        const next = fresh.map((item) => {
          const old = previous.find((output) => output.id === item.id);
          return old && JSON.stringify(old) === JSON.stringify(item) ? old : item;
        });
        return next.length === previous.length && next.every((item, index) => item === previous[index]) ? previous : next;
      });
    } catch (cause) { console.error("Failed to load notes sets", cause); }
  }, [recordingId]);

  useEffect(() => { void load(); }, [load, primaryNotes, props.isGenerating]);
  // Poll running sets; focus refresh picks up changes made in another tab.
  const hasOutputs = outputs.length > 0;
  const hasGeneratingOutput = outputs.some((output) => output.notes_status === "generating");
  useEffect(() => {
    const refresh = () => { void load(); };
    window.addEventListener("focus", refresh);
    const timer = hasGeneratingOutput ? setInterval(refresh, 3000) : undefined;
    return () => { window.removeEventListener("focus", refresh); clearInterval(timer); };
  }, [hasGeneratingOutput, load]);

  useEffect(() => {
    if (DEMO_MODE || !hasPrimaryNotes || props.isGenerating) return;
    let cancelled = false;
    void (async () => {
      try {
        const data = await getNotes(recordingId);
        if (!cancelled) setPrimaryTemplateId(data.notes_template_id ?? null);
      } catch (cause) { console.error("Failed to load the notes structure", cause); }
    })();
    return () => { cancelled = true; };
  }, [recordingId, hasPrimaryNotes, props.isGenerating]);

  const isTemplateUsed = (template: NotesTemplate) => outputs.some((output) => output.notes_template_id === template.id)
    || (Boolean(primaryNotes) && primaryTemplateId === template.id);

  const run = async (action: () => Promise<void>) => {
    mutation.current += 1;
    setBusy(true);
    setError(null);
    try { await action(); }
    catch (cause) { setError(getErrorMessage(cause, "Could not update the notes set.")); }
    finally { mutation.current += 1; setBusy(false); }
  };

  const generate = (templateId: number | null, outputId?: number, kind: "notes" | "glossary" = "notes", extractMore = false) => run(async () => {
    if (!canWrite) return;
    if (flushEditor.current && !await flushEditor.current()) return;
    const output = await actions.generateNotesOutput(recordingId, templateId,
      outputId === undefined ? { create_output: true, ...(kind === "glossary" ? { kind } : {}) }
        : { output_id: outputId, ...(extractMore ? { extract_more: true } : {}) });
    adoptOutput(output);
    setSelectedId(output.id);
  });

  const save = (id: number, notes: string, baseRevision: () => string | undefined): Promise<NotesSaveOutcome> => {
    if (!canWrite) return Promise.resolve({ status: "failed" });
    let queue = saveQueues.current.get(id);
    if (!queue) {
      queue = { chain: Promise.resolve(), queued: 0, ownRevision: undefined };
      saveQueues.current.set(id, queue);
    }
    const currentQueue = queue;
    // Like main notes, this tab's next save builds on its own preceding save;
    // a fresh edit still reads its original base when the queued write runs.
    const followsOwnSave = currentQueue.queued > 0;
    currentQueue.queued += 1;
    const write = async (): Promise<NotesSaveOutcome> => {
      mutation.current += 1;
      const revision = followsOwnSave ? currentQueue.ownRevision : baseRevision();
      currentQueue.ownRevision = revision;
      try {
        if (!revision) throw new Error("Reload the notes set before saving it again.");
        const output = await actions.saveNotesOutput(recordingId, id, notes, revision);
        currentQueue.ownRevision = output.notes_revision;
        setError(null);
        adoptOutput(output);
        return { status: "saved", revision: output.notes_revision };
      } catch (cause) {
        const current = notesConflictOf(cause);
        if (current) {
          setOutputs((previous) => previous.map((item) => item.id === id
            ? { ...item, notes: current.notes, notes_revision: current.notes_revision } : item));
          const resolution = new Promise<NotesConflictChoice>((resolve) => {
            setConflict({ id, notes, revision: current.notes_revision, resolve });
          });
          return { status: "conflict", resolution };
        }
        setError(getErrorMessage(cause, "Could not save the notes set. Your edits are still shown."));
        return { status: "failed" };
      } finally { mutation.current += 1; currentQueue.queued -= 1; }
    };
    const next = currentQueue.chain.then(write, write);
    currentQueue.chain = next;
    return next;
  };

  const cancel = async (runId: string) => run(async () => {
    if (!canWrite || selectedId === null) return;
    try { adoptOutput(await actions.cancelNotesOutput(recordingId, selectedId, runId)); }
    catch (cause) { await load(); throw cause; }
  });

  const remove = () => run(async () => {
    if (!canWrite || !selected) return;
    if (flushEditor.current && !await flushEditor.current()) return;
    await actions.deleteNotesOutput(recordingId, selected.id);
    setOutputs((previous) => previous.filter((item) => item.id !== selected.id));
    setSelectedId(null);
    setConfirmDelete(false);
  });

  const selectOutput = useStableCallback((id: number | null): boolean | Promise<boolean> => {
    if (id === selectedId) return true;
    const selectIfSaved = (saved: boolean) => { if (saved) setSelectedId(id); return saved; };
    const saved = flushEditor.current?.() ?? true;
    return typeof saved === "boolean" ? selectIfSaved(saved) : saved.then(selectIfSaved);
  });
  const labels = new Map<number, string>();
  const seen = new Map<string, number>();
  for (const output of outputs) {
    const count = (seen.get(output.name) ?? 0) + 1;
    seen.set(output.name, count);
    labels.set(output.id, count > 1 ? `${output.name} ${count}` : output.name);
  }

  const onTabKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    const ids = [null, ...outputs.map((output) => output.id)];
    const index = ids.indexOf(selected?.id ?? null);
    const targets: Record<string, number> = { ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: ids.length - 1 };
    if (!(event.key in targets)) return;
    event.preventDefault();
    const next = (targets[event.key] + ids.length) % ids.length;
    const tabs = event.currentTarget;
    const focusIfSelected = (selected: boolean) => {
      if (selected) tabs.querySelectorAll<HTMLElement>('[role="tab"]')[next]?.focus();
    };
    const changed = selectOutput(ids[next]);
    if (typeof changed === "boolean") focusIfSelected(changed);
    else void changed.then(focusIfSelected);
  };

  return <div className="flex h-full min-h-0 flex-col">
    {(hasOutputs || canWrite && primaryNotes) && <div className="flex flex-wrap items-center justify-between gap-2 border-b border-control-border p-2">
      {hasOutputs && <div role="tablist" aria-label="Notes sets" onKeyDown={onTabKeyDown} className="flex flex-wrap gap-1">
        <OutputTab id={null} label="Meeting notes" selected={!selected} onSelect={selectOutput} />
        {outputs.map((output) => <OutputTab key={output.id} id={output.id} label={labels.get(output.id)!}
          selected={selected?.id === output.id} onSelect={selectOutput} />)}
      </div>}
      {canWrite && <div className="flex gap-2">
        {primaryNotes && <NotesTemplatePicker label="Add notes set" disabled={busy}
          isTemplateUsed={isTemplateUsed} onSelect={(id) => void generate(id)}
          onSelectGlossary={() => void generate(null, undefined, "glossary")}
          glossaryUsed={outputs.some((output) => output.kind === "glossary")} />}
        {selected && <Button size="sm" variant="ghost" disabled={busy || selected.notes_status === "generating"}
          onClick={() => setConfirmDelete(true)}>Delete set</Button>}
      </div>}
    </div>}
    {(error || selected?.error_message) && <p role="alert" className="p-3 text-sm text-status-danger-fg">{error || selected?.error_message}</p>}
    {conflict && canWrite && <div role="alert" className="border-b border-control-border p-3 text-sm text-foreground">
      <p>This notes set changed in another tab or was edited by someone else. Choose which version to keep.</p>
      <div className="mt-2 flex gap-2">
        <Button size="sm" variant="ghost" onClick={() => { setConflict(null); conflict.resolve({ choice: "theirs" }); }}>Use saved version</Button>
        <Button size="sm" onClick={() => {
          setConflict(null);
          void save(conflict.id, conflict.notes, () => conflict.revision)
            .then((outcome) => conflict.resolve({ choice: "mine", outcome }));
        }}>Keep my edits</Button>
      </div>
    </div>}
    <div className="min-h-0 flex-1" role={hasOutputs ? "tabpanel" : undefined} id="notes-output-panel"
      aria-labelledby={hasOutputs ? `notes-output-${selected?.id ?? "primary"}` : undefined}>
      {selected?.kind === "glossary" ? <GlossaryOutputView key={selected.id} notes={selected.notes}
        canWrite={canWrite} busy={busy} isGenerating={selected.notes_status === "generating"}
        progress={selected.notes_progress} runId={selected.notes_run_id} onCancel={cancel}
        failed={Boolean(error || selected.error_message)}
        onRegenerate={() => void generate(null, selected.id)}
        onExtractMore={() => void generate(null, selected.id, "glossary", true)} />
        : selected ? <NotesView {...props} key={selected.id} notes={selected.notes} notesRevision={selected.notes_revision}
        onFlushReady={registerFlush}
        localHistory fixedTemplate activeTemplateId={selected.notes_template_id}
        isGenerating={selected.notes_status === "generating"} generatingStep={selected.notes_progress}
        notesRunId={selected.notes_run_id} onCancelNotes={cancel}
        onNotesChange={(notes, revision) => save(selected.id, notes, revision)}
        onGenerateNotes={() => generate(null, selected.id)}
        onFindAndReplace={async (find, replacement, options) => {
          await props.onFindAndReplace(find, replacement, options);
          await load();
        }}
        onExport={() => void run(() => exportContent(recordingId, ["notes"], "txt", {}, true, selected.id))} />
        : <NotesView {...props} key="primary" onFlushReady={registerFlush} />}
    </div>
    <ConfirmationModal isOpen={confirmDelete} onClose={() => setConfirmDelete(false)} onConfirm={() => void remove()}
      title="Delete notes set?" message={`Delete “${selected ? labels.get(selected.id) : "this set"}”? The meeting's first notes will be kept.`}
      confirmText="Delete set" isDangerous />
  </div>;
}
