import type { NotesOutput } from "@/types";

/** Coverage belongs to the saved notes, rather than the current capture clock. */
export default function GenerationCoverage({ coverage }: { coverage: NotesOutput["notes_coverage"] }) {
  const through = coverage?.generated_through_ms;
  if (through === undefined || !Number.isFinite(through) || through < 0) return null;
  const seconds = Math.floor(through / 1000);
  const minutes = Math.floor(seconds / 60);
  const remainder = seconds % 60;
  const duration = minutes > 0 ? `${minutes} min${remainder ? ` ${remainder} sec` : ""}` : `${seconds} sec`;
  return <p className="px-4 py-2 text-xs text-contrast-helper">
    Covers the first {duration}. Regenerate to include later speech.
  </p>;
}
