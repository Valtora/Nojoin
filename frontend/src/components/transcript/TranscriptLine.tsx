"use client";

import { ButtonBase, InputBase, TextareaBase } from '@/components/ui/nativeBases';
import { memo, useId, useMemo, useRef } from "react";

import { getColorByKey } from "@/lib/constants";
import { isImeComposing } from "@/lib/imeComposition";
import type { OutboxDraft } from "@/lib/notes/noteOutbox";
import { segmentEndMs, segmentStartMs } from "@/lib/notes/placement";
import {
  liveSpeakerDisplayName,
  segmentSpeakerDisplayName,
} from "@/lib/recordingSpeakerUtils";
import {
  describeSuggestedNameSource,
  nameCanBeDismissed,
  type SpeakerNameDecision,
} from "@/lib/speakerNameReview";
import {
  GlobalSpeaker,
  RecordingSpeaker,
  TranscriptSegment,
  TranscriptSpeakerAssignment,
} from "@/types";

import SpeakerAssignmentPopover from "../SpeakerAssignmentPopover";

import type {
  TranscriptLineActions,
  TranscriptOpenEditor,
} from "./_hooks/useTranscriptEditing";
import type { TextDecoration } from "./textDecorations";
import type { IndexedTranscriptSegment } from "./transcriptGroups";
import SpeakerNameReviewPopover from "./SpeakerNameReviewPopover";
import TranscriptLineBadges from "./TranscriptLineBadges";
import TranscriptLineMenu from "./TranscriptLineMenu";
import TranscriptLineText from "./TranscriptLineText";
import FinalWordingReview from "./FinalWordingReview";
import { lineIsSettling, LINE_SETTLING_REASON } from "@/lib/transcript/settling";
import OverlapIndicator from "./OverlapIndicator";
import { useSpeakerTurnHighlight } from "../speakers/SpeakerTurnHighlight";
import LiveSpeakerChip from "./LiveSpeakerChip";
import type { LiveLinePresentation, LiveTranscriptPresentation } from "./liveTranscriptPresentation";
import { isDiarisationPending } from "./pendingTranscriptGroups";
import PendingTranscriptContinuation, { type PendingContinuation } from "./PendingTranscriptContinuation";
import type { TranscriptLineShared } from "./TranscriptGroup";

/**
 * The line, its place among all the lines and its key, as separate props:
 * grouping wraps them anew whenever any line changes, and a line whose own
 * segment object is unchanged need not redraw.
 */
type TranscriptLineProps = Pick<IndexedTranscriptSegment, "segment" | "index" | "segmentId"> & {
  live?: LiveTranscriptPresentation;
  liveLine?: LiveLinePresentation;
  continuations?: readonly PendingContinuation[];
  lineShared?: TranscriptLineShared;
  /** Playback is inside this line. */
  isActive: boolean;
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
  /**
   * The first line of its speaker among those shown, the one that offers a
   * suggested name's Suggested chip: once per speaker, not on every line.
   */
  isSpeakersFirstLine: boolean;
  hasPendingRemoteUpdate: boolean;
  /** Its text or speaker changed in the last 15 s, after the view first showed it. */
  isRecentlyUpdated: boolean;
  decorations: readonly TextDecoration[];
  /** The marks of the words selection notes are on. */
  noteDecorations: readonly TextDecoration[];
  /** This line's speaker is being renamed. */
  isEditingSpeaker: boolean;
  /** This line's text is open in the editor. */
  isEditingText: boolean;
  /** Where this line's speaker popover sits, while it is open. */
  popoverAnchor: HTMLElement | null;
  actions: TranscriptLineActions;
  onAddNote: ((note: OutboxDraft) => string | null) | null;
  onPlayFrom: ((startSeconds: number) => void) | null;
  onSplitSegment: ((segment: TranscriptSegment, wordId: string) => Promise<boolean>) | null;
  onSetBackground?: ((segment: TranscriptSegment, background: boolean) => Promise<boolean>) | null;
  /** The open editor, for a line that shows it; null on every other line. */
  editor: TranscriptOpenEditor | null;
};

/**
 * One line of the finished transcript: its speaker (click to reassign,
 * double-click to rename), its pills, its ⋯ menu, and its text in a bubble,
 * which turns into an editor only from the menu's Edit text: a click on the
 * text selects it, for a note or a copy.
 *
 * Memoised: a playback tick or a keystroke in the find bar redraws only the
 * lines whose own props changed, so every prop is either a value or keeps its
 * identity until it means something new.
 */
function TranscriptLine({
  segment,
  index,
  segmentId,
  isActive,
  readOnly,
  allowProvisionalEdits,
  speakerMap,
  speakers,
  liveSpeakerLabels,
  globalSpeakers,
  speakerColors,
  onUpdateSegmentSpeaker,
  onReviewSpeakerName,
  isSpeakersFirstLine,
  hasPendingRemoteUpdate,
  isRecentlyUpdated,
  decorations,
  noteDecorations,
  isEditingSpeaker,
  isEditingText,
  popoverAnchor,
  actions,
  onAddNote,
  onPlayFrom,
  onSplitSegment,
  onSetBackground = null,
  editor,
  live,
  liveLine,
  continuations = [],
  lineShared,
}: TranscriptLineProps) {
  const settlingDescriptionId = useId();
  const highlighted = useSpeakerTurnHighlight().labels.includes(segment.speaker);
  const textDecorations = useMemo(
    () =>
      noteDecorations.length === 0
        ? decorations
        : decorations.length === 0
          ? noteDecorations
          : [...decorations, ...noteDecorations],
    [decorations, noteDecorations],
  );
  const isProvisional = segment.provisional === true;
  const pendingDiarisation = isDiarisationPending(segment);
  const isSegmentReadOnly = readOnly || pendingDiarisation ||
    (live !== undefined && !segment.settling_required) || lineIsSettling(segment) ||
    (isProvisional && !allowProvisionalEdits && !segment.settling_required);
  const speakerName = segmentSpeakerDisplayName(speakerMap, segment.speaker);
  // A live label is no speaker of the recording yet, so it has no name to
  // change; the line can still be assigned to a speaker.
  const canRenameSpeaker = liveSpeakerDisplayName(segment.speaker) === null;
  const recordingSpeaker = useMemo(
    () =>
      speakers.find(
        (speaker) =>
          speaker.diarization_label === segment.speaker &&
          !speaker.merged_into_id,
      ) ?? null,
    [speakers, segment.speaker],
  );
  const pendingSpeaker = recordingSpeaker?.name_pending ? recordingSpeaker : null;
  const canDismissPlainName =
    !isProvisional && !!onReviewSpeakerName && !!recordingSpeaker &&
    !recordingSpeaker.name_pending && nameCanBeDismissed(recordingSpeaker);
  // A provisional line's speaker may yet change, so its name is reviewed
  // once the line is final.
  const canReviewName =
    isSpeakersFirstLine && !isSegmentReadOnly && !isProvisional && !isEditingSpeaker;
  // A decision drops the chip, so focus goes to the speaker's name beside it.
  const speakerButtonRef = useRef<HTMLButtonElement>(null);
  const speakerColor = getColorByKey(speakerColors[segment.speaker] || "gray");
  const bubbleColor = pendingDiarisation
    ? "bg-surface-inset border-surface-border"
    : isActive
    ? "border-2 border-status-success-border bg-status-success-bg"
    : `${speakerColor.bg} ${speakerColor.border}`;

  return (
    <div
      data-segment-id={segmentId}
      data-testid={live ? "live-transcript-line" : undefined}
      data-line-index={live ? index : undefined}
      data-order-index={index}
      data-line-actions
      data-speaker-highlighted={highlighted || undefined}
      aria-describedby={live && lineIsSettling(segment) ? settlingDescriptionId : undefined}
      className={live
        ? `group/line${highlighted ? " rounded-lg outline-2 outline-action-border outline-offset-2" : ""}`
        : `group/line flex flex-col mb-3 last:mb-0 ${highlighted ? "rounded-lg outline-2 outline-action-border outline-offset-2" : ""}`}
    >
      {live && lineIsSettling(segment) ? <p id={settlingDescriptionId} hidden>{LINE_SETTLING_REASON}</p> : null}
      {/* Speaker Label */}
      <div className="flex flex-wrap items-baseline gap-2 mb-1">
        {pendingDiarisation ? null : live ? (liveLine?.speakerLabel ? (
          <LiveSpeakerChip
            label={liveLine.speakerLabel}
            name={speakerName}
            locked={liveLine.speakerLocked}
            onRename={!readOnly && live.onRenameLiveSpeaker && liveSpeakerDisplayName(segment.speaker) !== null
              ? live.onRenameLiveSpeaker : undefined}
            loadPeopleNames={live.loadPeopleNames}
            suggestion={liveLine.offersSuggestion && speakerName === liveSpeakerDisplayName(liveLine.speakerLabel)
              ? live.liveSpeakerSuggestions?.[liveLine.speakerLabel] : undefined}
            suggestionSource={live.liveSpeakerSuggestionSources?.[liveLine.speakerLabel]}
            onDismissSuggestion={!readOnly ? live.onDismissLiveSpeakerSuggestion : undefined}
          />
        ) : null) : isEditingSpeaker && editor ? (
          <InputBase
            data-ui-fill="card"
            data-ui-border="full"
            autoFocus
            type="text"
            value={editor.value}
            onChange={(e) => editor.setValue(e.target.value)}
            onBlur={editor.handleSpeakerRenameSubmit}
            onKeyDown={(e) => {
              if (isImeComposing(e)) return;
              if (e.key === "Enter") editor.handleSpeakerRenameSubmit();
              if (e.key === "Escape") editor.cancelSpeakerRename();
            }}
            onClick={(e) => e.stopPropagation()}
            className="text-sm font-bold text-status-info-fg bg-surface-card border border-status-info-border rounded px-1 py-0.5 focus:outline-none focus:ring-2 focus:ring-status-info-border"
          />
        ) : (
          <div className="relative">
            <ButtonBase
              ref={speakerButtonRef}
              onClick={(e) => {
                e.stopPropagation();
                if (isSegmentReadOnly) return;
                actions.toggleSpeakerPopover(segmentId, e.currentTarget);
              }}
              onDoubleClick={(e) => {
                e.stopPropagation();
                if (isSegmentReadOnly || !canRenameSpeaker) return;
                actions.startSpeakerRename(segmentId, segment.speaker, speakerName);
              }}
              disabled={isSegmentReadOnly}
              className={`text-base font-bold transition-colors text-left ${
                isProvisional ? speakerColor.text : "text-contrast-muted"
              } ${
                isSegmentReadOnly
                  ? "cursor-default"
                  : "hover:text-action-text"
              }`}
              title={
                isSegmentReadOnly
                  ? speakerName
                  : canRenameSpeaker
                    ? "Click to change speaker, Double-click to rename"
                    : "Click to change speaker"
              }
            >
              {speakerName}
            </ButtonBase>

            {popoverAnchor && !isSegmentReadOnly && (
              <SpeakerAssignmentPopover
                availableSpeakers={speakers}
                liveSpeakerLabels={liveSpeakerLabels}
                currentSpeakerLabel={segment.speaker}
                currentSpeakerName={speakerName}
                globalSpeakers={globalSpeakers}
                speakerColors={speakerColors}
                targetElement={popoverAnchor}
                dismissibleName={canDismissPlainName ? speakerName : undefined}
                onDismissName={canDismissPlainName && onReviewSpeakerName
                  ? () => onReviewSpeakerName(segment.speaker, speakerName, "dismiss")
                  : undefined}
                onSelect={(assignment) => {
                  void onUpdateSegmentSpeaker(segment, assignment);
                  actions.closeSpeakerPopover();
                }}
                onClose={actions.closeSpeakerPopover}
              />
            )}
          </div>
        )}

        {!live && pendingSpeaker && onReviewSpeakerName && canReviewName && (
          <SpeakerNameReviewPopover
            label={segment.speaker}
            name={speakerName}
            reason={describeSuggestedNameSource(pendingSpeaker)}
            onReview={onReviewSpeakerName}
            focusAfterDecision={() => speakerButtonRef.current?.focus()}
          />
        )}

        {!live && <TranscriptLineBadges
          segment={segment}
          showRevised={isRecentlyUpdated && !isEditingText}
          hasPendingRemoteUpdate={hasPendingRemoteUpdate}
        />}

        <OverlapIndicator segment={segment} speakerMap={speakerMap} />

        <TranscriptLineMenu
          segment={segment}
          segmentId={segmentId}
          speakerName={pendingDiarisation ? null : speakerName}
          isSegmentReadOnly={isSegmentReadOnly}
          actions={actions}
          onAddNote={onAddNote}
          onPlayFrom={onPlayFrom}
          onSplitSegment={onSplitSegment}
          onSetBackground={onSetBackground}
          readOnly={readOnly}
          isEditingText={isEditingText}
          isChangingSpeaker={popoverAnchor !== null}
          live={live}
          speakers={speakers}
          liveSpeakerLabels={liveSpeakerLabels}
        />
      </div>
      {liveLine?.sourceLabel ? (
        <div className="mb-1 text-[11px] font-semibold uppercase tracking-[0.18em] text-action-text">
          {liveLine.sourceLabel}
        </div>
      ) : null}

      {/* Transcript Text */}
      <div
        id={`segment-${segmentId}`}
        data-ui-reading="bubble"
        className={`p-3 rounded-2xl rounded-tl-none w-full transition-colors border ${bubbleColor} ${
          isEditingText ? "ring-2 ring-status-info-border" : ""
        } ${
          isProvisional
            ? "border-dashed border-2 shadow-card"
            : ""
        }${!live && segment.background === true ? " opacity-60" : ""}`}
      >
        {isEditingText && editor ? (
          <TextareaBase
            autoFocus
            value={editor.value}
            onChange={(e) => editor.setValue(e.target.value)}
            onBlur={() => editor.handleTextSubmit(segment)}
            onKeyDown={(e) => editor.handleKeyDown(e, segment)}
            className="w-full bg-transparent resize-none outline-none text-foreground leading-relaxed"
            rows={Math.max(2, Math.ceil(editor.value.length / 80))}
          />
        ) : (
          <TranscriptLineText
            text={segment.text}
            segmentId={segmentId}
            startMs={segmentStartMs(segment)}
            endMs={segmentEndMs(segment)}
            settlingRequired={segment.settling_required}
            settling={lineIsSettling(segment)}
            words={segment.words}
            decorations={textDecorations}
            className={`${continuations.length ? "inline " : ""}leading-relaxed whitespace-pre-wrap ${(live || pendingDiarisation) && !segment.settling_required
              ? "italic text-contrast-helper" : "text-contrast-muted"}`}
          />
        )}
        {lineShared && continuations.map((continuation, at) => (
          <PendingTranscriptContinuation key={continuation.item.segmentId} {...continuation}
            previous={at === 0 ? segment : continuations[at - 1].item.segment} lineShared={lineShared} />
        ))}
      </div>
      <FinalWordingReview segment={segment} />
    </div>
  );
}

export default memo(TranscriptLine);
