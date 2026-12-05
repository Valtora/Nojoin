"use client";

import { useEffect, useRef, useState } from "react";

import { cn } from "@/lib/cn";
import { recordingGistLabel } from "@/lib/recordingPresentation";
import type { Recording } from "@/types";

/**
 * The meeting's summary under its title, where a keyboard or a touch screen
 * reaches it as well as a pointer. The header is sticky, so a summary longer
 * than two lines shows those two and a Show more button.
 */
export default function RecordingGistLine({
  recording,
  className,
}: {
  recording: Pick<Recording, "gist" | "gist_live">;
  className?: string;
}) {
  const label = recordingGistLabel(recording);
  const textRef = useRef<HTMLParagraphElement>(null);
  const [overflows, setOverflows] = useState(false);
  const [expanded, setExpanded] = useState(false);

  useEffect(() => {
    const text = textRef.current;
    if (!text || expanded) return;
    const measure = () => setOverflows(text.scrollHeight > text.clientHeight + 1);
    const observer =
      typeof ResizeObserver === "undefined" ? null : new ResizeObserver(measure);
    observer?.observe(text);
    // The first measurement, after layout, from the browser's own callback.
    const frame = requestAnimationFrame(measure);
    return () => {
      cancelAnimationFrame(frame);
      observer?.disconnect();
    };
  }, [label, expanded]);

  if (!label) return null;

  return (
    <div data-recording-gist className={className}>
      <p
        ref={textRef}
        className={cn(
          "text-sm leading-snug text-contrast-helper",
          !expanded && "line-clamp-2",
        )}
      >
        {label}
      </p>
      {overflows || expanded ? (
        <button
          type="button"
          aria-expanded={expanded}
          onClick={() => setExpanded((open) => !open)}
          className="mt-0.5 inline-flex min-h-6 items-center rounded-sm text-xs font-semibold text-action-text hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus-ring pointer-coarse:min-h-11"
        >
          {expanded ? "Show less" : "Show more"}
        </button>
      ) : null}
    </div>
  );
}
