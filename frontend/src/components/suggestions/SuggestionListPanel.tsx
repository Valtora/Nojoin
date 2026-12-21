"use client";

import type { ReactNode, Ref } from "react";
import { Loader2, RefreshCw, Sparkles } from "lucide-react";

import Button from "@/components/ui/Button";
import { TOUCH_TARGET_HEIGHT } from "@/components/ui/touchTarget";

import type { SuggestionList } from "./useSuggestionList";

export interface SuggestionListWords {
  notProcessed: string;
  loading: string;
  /** What the tab can do, shown with its start button before any run. */
  intro: ReactNode;
  start: string;
  running: string;
  failed: string;
  /** The count of the suggestions still listed, beside the heading. */
  count: (shown: number) => string;
  allHandled: string;
  noneFound: string;
}

interface SuggestionListPanelProps<Item> {
  title: string;
  icon: ReactNode;
  /** Takes focus once the last row is added or dismissed (`useRowFocus`). */
  headingRef: Ref<HTMLHeadingElement>;
  /** One line under the heading on where added suggestions go. */
  explanation: ReactNode;
  processed: boolean;
  loading: boolean;
  loadError: string | null;
  onRetryLoad: () => void;
  list: SuggestionList<Item> | null;
  starting: boolean;
  generating: boolean;
  onGenerate: () => void;
  notice: string | null;
  addingAll: boolean;
  /** A row is adding or dismissing, which Add all waits for. */
  rowBusy: boolean;
  onAddAll: (suggestions: Item[]) => void;
  words: SuggestionListWords;
  /** The rows, given the suggestions still listed. */
  children: (suggestions: Item[]) => ReactNode;
}

/**
 * What the meeting page's suggestion tabs share around their rows: a compact
 * header with the heading, the count, **Refresh** and **Add all** on one line
 * and one line of explanation under it; the processing and loading states;
 * the start button before any run; and the run's progress and failure.
 * Glossary and Tasks each bring their own rows (`SuggestionRow`) and words.
 */
export default function SuggestionListPanel<Item>({
  title,
  icon,
  headingRef,
  explanation,
  processed,
  loading,
  loadError,
  onRetryLoad,
  list,
  starting,
  generating,
  onGenerate,
  notice,
  addingAll,
  rowBusy,
  onAddAll,
  words,
  children,
}: SuggestionListPanelProps<Item>) {
  const suggestions = list?.suggestions ?? [];
  const neverRun = list !== null && list.status === "pending" && list.total === 0;
  const ran = processed && list !== null && !neverRun;

  const body = () => {
    if (!processed) {
      return <p className="text-sm text-contrast-helper">{words.notProcessed}</p>;
    }
    if (loading && !list) {
      return (
        <p role="status" className="text-sm text-contrast-helper">
          {words.loading}
        </p>
      );
    }
    if (loadError && !list) {
      return (
        <div className="flex flex-col items-start gap-2">
          <p role="alert" className="text-sm text-contrast-helper">
            {loadError}
          </p>
          <Button size="sm" onClick={onRetryLoad} className={TOUCH_TARGET_HEIGHT}>
            Try again
          </Button>
        </div>
      );
    }
    if (!list) return null;
    const { total, status } = list;
    const empty = suggestions.length
      ? null
      : total
        ? words.allHandled
        : status === "completed"
          ? words.noneFound
          : null;

    return (
      <>
        {neverRun && !generating && (
          <div className="flex flex-col items-start gap-3">
            <p className="text-sm text-contrast-helper">{words.intro}</p>
            <Button
              variant="primary"
              size="sm"
              loading={starting}
              iconLeft={<Sparkles className="h-3.5 w-3.5" aria-hidden="true" />}
              onClick={onGenerate}
              className={TOUCH_TARGET_HEIGHT}
            >
              {words.start}
            </Button>
          </div>
        )}

        {generating && (
          <p role="status" className="flex items-start gap-2 text-sm text-contrast-helper">
            <Loader2
              className="mt-0.5 h-4 w-4 shrink-0 animate-spin text-action-text"
              aria-hidden="true"
            />
            {words.running}
          </p>
        )}

        {status === "error" && !generating && (
          <div
            role="alert"
            className="rounded-surface-subtle border border-status-danger-border bg-status-danger-bg px-3 py-2 text-sm text-status-danger-fg"
          >
            {list.error_message || words.failed}
          </div>
        )}

        {notice && (
          <p
            role="alert"
            className="rounded-surface-subtle border border-status-warning-border bg-status-warning-bg px-3 py-2 text-sm text-status-warning-fg"
          >
            {notice}
          </p>
        )}

        {!neverRun && empty && <p className="text-sm text-contrast-helper">{empty}</p>}

        {suggestions.length > 0 && children(suggestions)}
      </>
    );
  };

  return (
    <div className="space-y-3">
      <div>
        <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
          <h3
            ref={headingRef}
            tabIndex={-1}
            className="mr-auto flex min-w-0 items-baseline gap-2 text-sm font-semibold text-foreground focus-visible:outline-2 focus-visible:outline-focus-ring"
          >
            <span className="flex items-center gap-2 self-center">
              {icon}
              {title}
            </span>
            {ran && suggestions.length > 0 && (
              <span className="text-xs font-normal text-contrast-helper">
                {words.count(suggestions.length)}
              </span>
            )}
          </h3>
          {ran && (
            <div className="flex items-center gap-2">
              <Button
                size="sm"
                loading={starting || generating}
                iconLeft={<RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />}
                onClick={onGenerate}
                className={TOUCH_TARGET_HEIGHT}
              >
                {list?.status === "error" && list.total === 0 ? "Try again" : "Refresh"}
              </Button>
              {suggestions.length > 0 && (
                <Button
                  variant="primary"
                  size="sm"
                  loading={addingAll}
                  disabled={rowBusy}
                  onClick={() => onAddAll(suggestions)}
                  className={TOUCH_TARGET_HEIGHT}
                >
                  Add all
                </Button>
              )}
            </div>
          )}
        </div>
        <p className="mt-0.5 text-xs text-contrast-helper">{explanation}</p>
      </div>
      {body()}
    </div>
  );
}
