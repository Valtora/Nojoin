"use client";

import { memo } from "react";
import { Pause, Play } from "lucide-react";

import type { OutboxDraft } from "@/lib/notes/noteOutbox";
import { formatTimelineMs } from "@/lib/notes/placement";
import { segmentSpeakerDisplayName } from "@/lib/recordingSpeakerUtils";
import type { SpeakerNameDecision } from "@/lib/speakerNameReview";
import {
  GlobalSpeaker,
  RecordingSpeaker,
  TranscriptSegment,
  TranscriptSpeakerAssignment,
} from "@/types";

import IconButton from "../ui/IconButton";
import { TOUCH_TARGET_SQUARE } from "../ui/touchTarget";

import type {
  SpeakerPopover,
  TranscriptLineActions,
  TranscriptOpenEditor,
} from "./_hooks/useTranscriptEditing";
import { sameDecorations, type TextDecoration } from "./textDecorations";
import { formatTime } from "./transcriptDisplay";
import {
  LINE_KEY_SEPARATOR,
  sameGroup,
  type IndexedTranscriptSegment,
  type TranscriptGroup as TranscriptGroupData,
} from "./transcriptGroups";
import TranscriptLine from "./TranscriptLine";
import { type LiveLinePresentation,
  type LiveTranscriptPresentation } from "./liveTranscriptPresentation";
import { isDiarisationPending, pendingTranscriptRuns } from "./pendingTranscriptGroups";
import { NO_OVERLAPS, OverlapContext, sameOverlaps } from "./OverlapIndicator";

/** What every line of the view shares; memoised by the view. */
export interface TranscriptLineShared {
  preserveLiveIdentity?: boolean;
  live?: LiveTranscriptPresentation;
  liveLines?: ReadonlyMap<string, LiveLinePresentation>;
  readOnly: boolean;
  allowProvisionalEdits: boolean;
  speakerMap: Record<string, string>;
  speakers: readonly RecordingSpeaker[];
  liveSpeakerLabels?: Readonly<Record<string, string>>;
  globalSpeakers: GlobalSpeaker[];
  speakerColors: Record<string, string>;
  onUpdateSegmentSpeaker: (
    segment: TranscriptSegment,
    assignment: TranscriptSpeakerAssignment,
  ) => boolean | void | Promise<boolean | void>;
  /** Confirms or dismisses a suggested speaker name; null where names can't be reviewed. */
  onReviewSpeakerName:
    | ((label: string, name: string, decision: SpeakerNameDecision) => Promise<void>)
    | null;
  pendingRemoteUtteranceIds: ReadonlySet<string>;
  actions: TranscriptLineActions;
  /** Queues a note on a line; null where notes can't be added. */
  onAddNote: ((note: OutboxDraft) => string | null) | null;
  /** Plays on from a line's start, in seconds; null where playback is off. */
  onPlayFrom: ((startSeconds: number) => void) | null;
  onSplitSegment: ((segment: TranscriptSegment, wordId: string) => Promise<boolean>) | null;
  /** Moves a line to the background or restores it; null or absent where lines can't be. */
  onSetBackground?: ((segment: TranscriptSegment, background: boolean) => Promise<boolean>) | null;
}

/** "Alex", "Alex and Blair", "Alex, Blair, and Sam". */
const SPEAKER_LIST = new Intl.ListFormat("en", { type: "conjunction" });

interface TranscriptGroupProps {
  group: TranscriptGroupData;
  /** Every line's overlapping lines; compared only for this group's own lines. */
  overlaps: ReadonlyMap<TranscriptSegment, readonly TranscriptSegment[]>;
  isGroupActive: boolean;
  /** Playback is running and inside this group: false for every other group. */
  isPlaying: boolean;
  onPlaySegment: (start: number, end: number) => void;
  onPause: () => void;
  onResume: () => void;
  disableSegmentPlayback: boolean;
  /** Where each speaker first appears among the shown lines. */
  speakerDisplayOrder: ReadonlyMap<string, number>;
  /** Each speaker's first shown line, by key. */
  speakerFirstLines: ReadonlyMap<string, string>;
  lineShared: TranscriptLineShared;
  /** Keys of this group's lines that playback is inside, one per line. */
  activeLineKeys: string;
  /** Keys of this group's lines revised in the last 15 s, one per line. */
  recentLineKeys: string;
  searchDecorations: (segmentId: string) => readonly TextDecoration[];
  /** Each line's marks of the words selection notes are on. */
  noteDecorations: (segmentId: string) => readonly TextDecoration[];
  /** The line whose speaker rename is open. */
  editingSpeakerLineId: string | null;
  editingTextId: string | null;
  activePopover: SpeakerPopover | null;
  /** The open editor when one of this group's lines shows it, else null. */
  editor: TranscriptOpenEditor | null;
}

/**
 * A run of lines that overlap in time, under one timestamp and play button.
 * Every credited line stays in reading order, with its own overlap disclosure.
 *
 * Memoised, like its lines: the view hands it values and lists of keys that
 * change only when something in this group does, so a playback tick redraws
 * the groups it enters and leaves and no others.
 */
function TranscriptGroup({
  group,
  overlaps,
  isGroupActive,
  isPlaying,
  onPlaySegment,
  onPause,
  onResume,
  disableSegmentPlayback,
  speakerDisplayOrder,
  speakerFirstLines,
  lineShared,
  activeLineKeys,
  recentLineKeys,
  searchDecorations,
  noteDecorations,
  editingSpeakerLineId,
  editingTextId,
  activePopover,
  editor,
}: TranscriptGroupProps) {
  /** The play button pauses this group's playback rather than starting it. */
  const pauses = isGroupActive && isPlaying;
  const { speakerMap, speakerColors } = lineShared;
  const timeLabel = lineShared.live ? formatTimelineMs(Math.max(0, group.start) * 1000) : formatTime(group.start);
  const activeKeys = activeLineKeys.split(LINE_KEY_SEPARATOR);
  const recentKeys = recentLineKeys.split(LINE_KEY_SEPARATOR);

  const renderLine = ([item, ...continuations]: IndexedTranscriptSegment[], at: number) => {
    const { segment, segmentId } = item;
    const isEditingSpeaker = editingSpeakerLineId === segmentId;
    const isEditingText = editingTextId === segmentId;
    return (
      // The overlap marker reads its line's overlaps from its own provider, so
      // a neighbour's change redraws the marker, not the memoised line. A live
      // group holds one line, whose identity across rewrites is the group's.
      <OverlapContext.Provider key={lineShared.preserveLiveIdentity ? at : segmentId}
        value={overlaps.get(segment) ?? NO_OVERLAPS}>
      <TranscriptLine
        segment={segment}
        index={item.index}
        segmentId={segmentId}
        isActive={[item, ...continuations].some((line) => activeKeys.includes(line.segmentId))}
        continuations={continuations.length ? continuations.map((line) => ({
          item: line, decorations: searchDecorations(line.segmentId), noteDecorations: noteDecorations(line.segmentId),
        })) : undefined}
        lineShared={continuations.length ? lineShared : undefined}
        readOnly={lineShared.readOnly}
        allowProvisionalEdits={lineShared.allowProvisionalEdits}
        speakerMap={speakerMap}
        speakers={lineShared.speakers}
        liveSpeakerLabels={lineShared.liveSpeakerLabels}
        globalSpeakers={lineShared.globalSpeakers}
        speakerColors={speakerColors}
        onUpdateSegmentSpeaker={lineShared.onUpdateSegmentSpeaker}
        onReviewSpeakerName={lineShared.onReviewSpeakerName}
        isSpeakersFirstLine={speakerFirstLines.get(segment.speaker) === segmentId}
        hasPendingRemoteUpdate={
          typeof segment.id === "string" &&
          lineShared.pendingRemoteUtteranceIds.has(segment.id)
        }
        isRecentlyUpdated={recentKeys.includes(segmentId)}
        decorations={searchDecorations(segmentId)}
        noteDecorations={noteDecorations(segmentId)}
        isEditingSpeaker={isEditingSpeaker}
        isEditingText={isEditingText}
        popoverAnchor={activePopover?.segmentId === segmentId ? activePopover.anchor : null}
        actions={lineShared.actions}
        onAddNote={lineShared.onAddNote}
        onPlayFrom={lineShared.onPlayFrom}
        onSplitSegment={lineShared.onSplitSegment}
        onSetBackground={lineShared.onSetBackground ?? null}
        editor={isEditingSpeaker || isEditingText ? editor : null}
        live={lineShared.live}
        liveLine={lineShared.liveLines?.get(segmentId)}
      />
      </OverlapContext.Provider>
    );
  };

  // Only the speakers the lines show: a capture's line with no speaker yet
  // reads as UNKNOWN underneath, which the play label must not name (#840).
  const shownSpeakers = new Set<string>();
  for (const { segment, segmentId } of group.items) {
    const shown = !isDiarisationPending(segment) &&
      (!lineShared.live || Boolean(lineShared.liveLines?.get(segmentId)?.speakerLabel));
    if (shown) shownSpeakers.add(segment.speaker);
    for (const other of segment.overlapping_speakers ?? []) {
      if (other !== "UNKNOWN") shownSpeakers.add(other);
    }
  }
  const involvedSpeakers = Array.from(group.involved).filter((speaker) => shownSpeakers.has(speaker)).sort((left, right) => {
    const leftOrder = speakerDisplayOrder.get(left) ?? Number.MAX_SAFE_INTEGER;
    const rightOrder = speakerDisplayOrder.get(right) ?? Number.MAX_SAFE_INTEGER;

    if (leftOrder !== rightOrder) {
      return leftOrder - rightOrder;
    }

    return segmentSpeakerDisplayName(speakerMap, left).localeCompare(
      segmentSpeakerDisplayName(speakerMap, right),
    );
  });

  return (
    <div
      className={`flex gap-3 px-2 group ${isGroupActive ? "opacity-100" : "opacity-90"} transition-opacity`}
    >
      {/* Timestamp & Play Control */}
      <div className="flex flex-col items-end min-w-16 md:min-w-[60px] pt-1 mt-1">
        <span className="text-sm text-contrast-icon-muted font-mono mb-1">
          {timeLabel}
        </span>
        <IconButton
            data-ui-fill={(isGroupActive) ? "status-success" : "inset"}
            data-ui-hover={(isGroupActive) ? "status-success" : "action"}
            size="sm"
            // Who and when, so two groups in the same second differ.
            aria-label={[
              pauses ? "Pause" : "Play",
              ...(involvedSpeakers.length > 0
                ? [SPEAKER_LIST.format(involvedSpeakers.map((speaker) =>
                    segmentSpeakerDisplayName(speakerMap, speaker)))]
                : []),
              `at ${timeLabel}`,
            ].join(" ")}
            title={pauses ? "Pause segment" : "Play segment"}
            disabled={disableSegmentPlayback}
            onClick={() => {
              if (isGroupActive) {
                if (isPlaying) onPause();
                else onResume();
              } else {
                onPlaySegment(group.start, group.end);
              }
            }}
            className={`rounded-full ${TOUCH_TARGET_SQUARE} ${
              isGroupActive
                ? "bg-status-success-bg text-foreground hover:bg-status-success-bg hover:text-foreground"
                : "bg-surface-inset text-contrast-helper hover:bg-action hover:text-action-on"
            }`}
            icon={
              pauses ? (
                <Pause aria-hidden="true" className="fill-current" />
              ) : (
                <Play aria-hidden="true" className="fill-current" />
              )
            }
        />
      </div>

      {/* Content */}
      <div className="flex-1 min-w-0">
        <div className="flex flex-col w-full">{pendingTranscriptRuns(group.items).map(renderLine)}</div>
      </div>
    </div>
  );
}

/**
 * Every prop by identity, except four that are rebuilt more often than they
 * change: the group, which grouping makes anew whenever any line changes; the
 * speaker order, which only matters for this group's speakers; and the search
 * and note decorations, functions that are new whenever any line's marks
 * change. Those compare by what this group would draw from them.
 */
function sameLiveLine(left: LiveLinePresentation | undefined, right: LiveLinePresentation | undefined): boolean {
  return left === right || !!left && !!right &&
    left.sourceLabel === right.sourceLabel && left.speakerLabel === right.speakerLabel &&
    left.speakerLocked === right.speakerLocked && left.offersSuggestion === right.offersSuggestion;
}

function sameLineShared(previous: TranscriptGroupProps, next: TranscriptGroupProps): boolean {
  const left = previous.lineShared;
  const right = next.lineShared;
  const keys = Object.keys(right) as (keyof TranscriptLineShared)[];
  return keys.length === Object.keys(left).length && keys.every((key) => {
    if (key === "liveLines") return next.group.items.every(({ segmentId }) =>
      sameLiveLine(left.liveLines?.get(segmentId), right.liveLines?.get(segmentId)));
    if (key === "live" && left.live && right.live) {
      const liveKeys = Object.keys(right.live) as (keyof LiveTranscriptPresentation)[];
      return liveKeys.length === Object.keys(left.live).length &&
        // Where a proposal was heard only places it, which `liveLines` carries.
        liveKeys.every((liveKey) => liveKey === "liveSpeakerSuggestionStarts" || (
          liveKey === "liveSpeakerSuggestions" || liveKey === "liveSpeakerSuggestionSources"
            // Only one line per speaker offers a proposal, so a proposal
            // redraws that line's group alone.
            ? next.group.items.every(({ segmentId }) => {
              const line = right.liveLines?.get(segmentId);
              const label = line?.offersSuggestion ? line.speakerLabel : null;
              return !label || left.live![liveKey]?.[label] === right.live![liveKey]?.[label];
            })
            : Object.is(left.live![liveKey], right.live![liveKey])));
    }
    return Object.is(left[key], right[key]);
  });
}

function sameGroupProps(previous: TranscriptGroupProps, next: TranscriptGroupProps): boolean {
  const keys = Object.keys(next) as (keyof TranscriptGroupProps)[];
  return (
    keys.length === Object.keys(previous).length &&
    keys.every((key) => {
      switch (key) {
        case "group":
          return sameGroup(previous.group, next.group);
        case "overlaps":
          return next.group.items.every(({ segment }) => sameOverlaps(
            previous.overlaps.get(segment) ?? NO_OVERLAPS, next.overlaps.get(segment) ?? NO_OVERLAPS,
          ));
        case "lineShared":
          return sameLineShared(previous, next);
        case "speakerDisplayOrder":
          return [...next.group.involved].every(
            (speaker) =>
              previous.speakerDisplayOrder.get(speaker) === next.speakerDisplayOrder.get(speaker),
          );
        case "speakerFirstLines":
          return next.group.items.every(
            ({ segment, segmentId }) =>
              (previous.speakerFirstLines.get(segment.speaker) === segmentId) ===
              (next.speakerFirstLines.get(segment.speaker) === segmentId),
          );
        case "searchDecorations":
        case "noteDecorations":
          return next.group.items.every(({ segmentId }) =>
            sameDecorations(previous[key](segmentId), next[key](segmentId)),
          );
        default:
          return Object.is(previous[key], next[key]);
      }
    })
  );
}

export default memo(TranscriptGroup, sameGroupProps);
