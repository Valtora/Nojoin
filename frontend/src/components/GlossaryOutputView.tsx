"use client";

import { useEffect, useRef, useState } from "react";
import { getSettings, updateSettings } from "@/lib/api";
import { getErrorMessage } from "@/lib/errors";
import Button from "./ui/Button";
import { InputBase } from "./ui/nativeBases";

interface Props {
  notes: string | null;
  isGenerating: boolean;
  failed: boolean;
  canWrite: boolean;
  busy: boolean;
  progress: string | null;
  runId: string | null;
  onCancel: (runId: string) => Promise<void>;
  onRegenerate: () => void;
  onExtractMore: () => void;
}

/** Match current entries and the older bullet, equals and heard-as glossary formats. */
function termKey(line: string): string {
  const entry = line.trim().replace(/^[-*+]\s+/, "");
  const positions = [entry.indexOf(":"), entry.indexOf("="), entry.toLowerCase().indexOf(", heard as ")]
    .filter((index) => index >= 0);
  return entry.slice(0, positions.length ? Math.min(...positions) : entry.length).trim().toLowerCase();
}

function suggestions(notes: string | null): string[] {
  const seen = new Set<string>();
  return (notes ?? "").split("\n").map((line) => line.trim()).filter((line) => {
    const key = termKey(line);
    if (!key || !line.includes(":") || seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

/** Generated terms share the notes-set lifecycle; membership uses the personal settings API. */
export default function GlossaryOutputView({
  notes, isGenerating, failed, canWrite, busy, progress, runId, onCancel, onRegenerate, onExtractMore,
}: Props) {
  const [glossary, setGlossary] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [extract, setExtract] = useState<{ count: number; started: boolean } | null>(null);
  const savingRef = useRef(false);
  const entries = suggestions(notes);
  const personalTerms = new Set((glossary ?? "").split("\n").map(termKey));
  if (extract && isGenerating && !extract.started) setExtract({ ...extract, started: true });
  const nothingNew = !isGenerating && !failed
    && (notes === "" || (extract?.started === true && entries.length === extract.count));

  useEffect(() => {
    if (!canWrite) return;
    let cancelled = false;
    void getSettings().then((settings) => {
      if (!cancelled) setGlossary(settings.glossary_terms ?? "");
    }).catch((cause) => {
      if (!cancelled) setError(getErrorMessage(cause, "Could not load your glossary."));
    });
    return () => { cancelled = true; };
  }, [canWrite]);

  const toggle = async (entry: string, checked: boolean) => {
    if (savingRef.current || !canWrite) return;
    savingRef.current = true;
    setSaving(true);
    setError(null);
    setNotice(null);
    try {
      // Read before each mutation to preserve changes already saved in Settings.
      const fresh = (await getSettings()).glossary_terms ?? "";
      setGlossary(fresh);
      const lines = fresh.split("\n");
      const key = termKey(entry);
      const next = checked
        ? lines.some((line) => termKey(line) === key) ? fresh : [fresh.trimEnd(), entry].filter(Boolean).join("\n")
        // A different definition belongs to its author, even when its term matches.
        : lines.filter((line) => line.trim() !== entry).join("\n");
      if (!checked && lines.some((line) => termKey(line) === key && line.trim() !== entry)) {
        setNotice("Your glossary has its own line for this term. Change it in Settings > Transcription > Glossary.");
      }
      if (next !== fresh) {
        const saved = await updateSettings({ glossary_terms: next });
        setGlossary(saved.glossary_terms ?? next);
      }
    } catch (cause) {
      setError(getErrorMessage(cause, "Could not save your glossary."));
    } finally {
      savingRef.current = false;
      setSaving(false);
    }
  };

  return <div className="flex h-full min-h-0 flex-col">
    {canWrite && <div className="flex flex-wrap items-center gap-2 border-b border-control-border p-3">
      <Button size="sm" disabled={isGenerating || saving || busy}
        onClick={() => { setExtract({ count: entries.length, started: false }); onExtractMore(); }}>Find more terms</Button>
      <Button size="sm" disabled={isGenerating || saving || busy}
        onClick={() => { setExtract(null); onRegenerate(); }}>Replace suggestions</Button>
      {isGenerating && runId && <Button size="sm" variant="ghost" disabled={busy}
        onClick={() => { setExtract(null); void onCancel(runId); }}>Cancel</Button>}
    </div>}
    <div className="relative min-h-0 flex-1 space-y-3 overflow-y-auto p-4">
      <p className="text-sm text-contrast-helper">{canWrite
        ? "Check a term to add it to your personal glossary. Uncheck it to remove that exact line. Your own definitions are kept."
        : "Glossary suggestions for this meeting."}</p>
      {error && <p role="alert" className="text-sm text-status-danger-fg">{error}</p>}
      {notice && <p role="status" className="text-sm text-contrast-helper">{notice}</p>}
      {(isGenerating || saving || (canWrite && glossary === null && !error)) && <p role="status" className="text-sm text-contrast-helper">
        {isGenerating ? progress ?? "Extracting glossary suggestions…" : saving ? "Saving your glossary…" : "Loading your glossary…"}
      </p>}
      {nothingNew && <p role="status" className="text-sm text-contrast-helper">No new terms found.</p>}
      {!isGenerating && !nothingNew && !entries.length && <p className="text-sm text-contrast-helper">No glossary suggestions yet.</p>}
      <ul className="space-y-2">
        {entries.map((entry) => <li key={termKey(entry)}>
          <label className="flex items-start gap-3 rounded-lg p-2 hover:bg-surface-inset">
            {canWrite && <InputBase type="checkbox" checked={personalTerms.has(termKey(entry))}
              disabled={!canWrite || isGenerating || saving || busy || (glossary === null && !error)}
              onChange={(event) => void toggle(entry, event.target.checked)}
              className="mt-1 h-4 w-4 shrink-0 accent-action disabled:cursor-not-allowed" />}
            <span className="min-w-0 break-words text-sm text-foreground">{entry}</span>
          </label>
        </li>)}
      </ul>
    </div>
  </div>;
}
