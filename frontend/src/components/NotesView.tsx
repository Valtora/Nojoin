"use client";

import { ButtonBase, InputBase } from '@/components/ui/nativeBases';
import { SurfaceBase } from '@/components/ui/SurfaceBase';
import { useState, useEffect, useRef, memo } from "react";

import { DEMO_MODE } from "@/lib/demo";
import { isImeComposing } from "@/lib/imeComposition";
import {
  Search,
  ArrowRightLeft,
  Download,
  ChevronUp,
  ChevronDown,
  Undo2,
  Redo2,
  Sparkles,
  Loader2,
  Bold,
  Italic,
  Underline as UnderlineIcon,
  List,
  ListOrdered,
  Link as LinkIcon,
  Settings,
} from "lucide-react";
import { Editor } from "@tiptap/react";
import RichTextEditor from "./RichTextEditor";
import LinkModal from "./LinkModal";
import NotesGenerationControl from "./NotesGenerationControl";
import TableMenu from "./TableMenu";
import SpellCheckContextMenu from "./SpellCheckContextMenu";
import Fuse from "fuse.js";
import { spellCheckService } from "@/lib/spellCheckService";
import { getSpellCheckErrorAtPos } from "@/lib/SpellCheckExtension";
import { getSettings } from "@/lib/api";
import type { RecordingId } from "@/types";
import type { NotesSaveOutcome } from "@/lib/notesSave";
import { loadingButtonProps } from "@/components/ui/loadingButton";
import { useStableCallback } from "./transcript/_hooks/useStableCallback";

// Memoised so a poll or a notes step that changes nothing it shows does not
// redraw the editor.
const NotesEditor = memo(RichTextEditor);

/** Notes as the editor is given them: without the generated title, trimmed. */
function toDisplayNotes(notes: string | null): string | null {
  return notes ? notes.replace(/^#+\s*Meeting Notes\s*/i, "").trim() : null;
}

export interface NotesViewProps {
  recordingId: RecordingId;
  notes: string | null;
  /** Revision of ``notes``, the base a save of the edited text is checked against. */
  notesRevision?: string;
  /**
   * Saves the edited notes. ``baseRevision`` is read when the save runs: the
   * revision this text was edited from. A conflict's outcome settles once the
   * user has chosen between the other version and theirs.
   */
  onNotesChange: (
    notes: string,
    baseRevision: () => string | undefined,
  ) => Promise<NotesSaveOutcome> | void;
  onGenerateNotes: (notesTemplateId?: number | null) => Promise<void>;
  onCancelNotes?: (notesRunId: string) => Promise<void>;
  notesRunId?: string | null;
  /** Template that produced the current notes, for the picker's tick. */
  activeTemplateId?: number | null;
  onFindAndReplace: (
    find: string,
    replace: string,
    options?: { caseSensitive?: boolean; useRegex?: boolean },
  ) => void | Promise<void>;
  onUndo: () => void;
  onRedo: () => void;
  canUndo: boolean;
  canRedo: boolean;
  isGenerating: boolean;
  /** The step a long meeting's notes are on while they generate, if any. */
  generatingStep?: string | null;
  onExport: () => void;
  disableExport?: boolean;
  /**
   * Whether generating notes with AI is offered. Off for a meeting shared
   * with the caller to view; an editor generates on their own AI settings.
   */
  canGenerate?: boolean;
  /** Notes are shown but not edited: a meeting shared with the caller to view. */
  readOnly?: boolean;
  fixedTemplate?: boolean;
  localHistory?: boolean;
  /** Lets a notes-set tab keep its editor mounted until pending edits are saved. */
  onFlushReady?: (flush: (() => boolean | Promise<boolean>) | null) => void;
}

export default function NotesView({
  notes,
  notesRevision,
  onNotesChange,
  onGenerateNotes,
  onCancelNotes,
  notesRunId,
  activeTemplateId = null,
  onFindAndReplace,
  onUndo,
  onRedo,
  canUndo,
  canRedo,
  isGenerating,
  generatingStep = null,
  onExport,
  disableExport = false,
  canGenerate = true,
  readOnly = false,
  fixedTemplate = false,
  localHistory = false,
  onFlushReady,
}: NotesViewProps) {
  const editingDisabled = readOnly || fixedTemplate && isGenerating;
  const displayNotes = toDisplayNotes(notes);
  const generateNotesLabel = displayNotes
    ? "Regenerate Notes"
    : "Generate Notes";

  // Editing State
  const [localNotes, setLocalNotes] = useState(displayNotes || "");
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [editor, setEditor] = useState<Editor | null>(null);
  const lastSavedNotes = useRef(displayNotes || "");
  const saveTimeoutRef = useRef<NodeJS.Timeout | null>(null);
  const pendingSaveRef = useRef<(() => Promise<NotesSaveOutcome | void>) | null>(null);
  const latestSaveRef = useRef<Promise<NotesSaveOutcome | void> | null>(null);

  // Switching output tabs must save a pending edit to the tab it came from.
  useEffect(() => () => {
    if (saveTimeoutRef.current) clearTimeout(saveTimeoutRef.current);
    pendingSaveRef.current?.();
  }, []);

  // Find & Replace State
  const [showSearch, setShowSearch] = useState(false);
  const [showReplace, setShowReplace] = useState(false);
  const [showSettings, setShowSettings] = useState(false);
  const [findText, setFindText] = useState("");
  const [replaceText, setReplaceText] = useState("");
  const [caseSensitive, setCaseSensitive] = useState(false);
  const [isFuzzy, setIsFuzzy] = useState(false);
  const [useRegex, setUseRegex] = useState(false);

  // Link Modal State
  const [isLinkModalOpen, setIsLinkModalOpen] = useState(false);
  const [linkModalUrl, setLinkModalUrl] = useState("");

  // Spell Check Context Menu State
  const [spellCheckMenu, setSpellCheckMenu] = useState<{
    x: number;
    y: number;
    word: string;
    suggestions: string[];
    from: number;
    to: number;
  } | null>(null);

  // Search Matches State
  const [matches, setMatches] = useState<
    { startIndex: number; length: number }[]
  >([]);
  const [currentMatchIndex, setCurrentMatchIndex] = useState(-1);

  // Several people may edit a shared meeting's notes. The editor's text keeps
  // the revision it was edited from, and a save is checked against it. While
  // the text holds changes not yet saved, or a save the server refused, notes
  // arriving from a poll wait rather than replace it, and do not move the base:
  // otherwise a stale save would pass the check and drop someone's edit.
  const baseRevisionRef = useRef(notesRevision);
  const holdRef = useRef(false);
  const savesInFlightRef = useRef(0);
  const incomingRef = useRef({ displayNotes, notesRevision });
  incomingRef.current = { displayNotes, notesRevision };

  useEffect(() => {
    if (!holdRef.current) baseRevisionRef.current = notesRevision;
  }, [notesRevision]);

  // Update localNotes when notes prop changes externally
  useEffect(() => {
    if (holdRef.current) return;
    const normalizedProp = displayNotes || "";
    // Updates local state if prop differs from local and last saved value.
    // A save comes back here in its display form, while lastSavedNotes holds
    // the editor's own Markdown, which ends in a newline after a table. Compare
    // like with like, or a save's echo replaces what was typed while it was in
    // flight (#1074).
    if (normalizedProp !== (toDisplayNotes(lastSavedNotes.current) ?? "")) {
      setLocalNotes(normalizedProp);
      lastSavedNotes.current = normalizedProp;
    }
  }, [displayNotes]);

  /** Let go of the held text and show the notes as they are now. */
  const adoptIncoming = () => {
    if (saveTimeoutRef.current) clearTimeout(saveTimeoutRef.current);
    saveTimeoutRef.current = null;
    pendingSaveRef.current = null;
    holdRef.current = false;
    const { displayNotes: incoming, notesRevision: revision } = incomingRef.current;
    setLocalNotes(incoming || "");
    lastSavedNotes.current = incoming || "";
    baseRevisionRef.current = revision;
  };

  const releaseIfSettled = () => {
    if (savesInFlightRef.current === 0 && !saveTimeoutRef.current) {
      holdRef.current = false;
    }
  };

  const followOutcome = (outcome: NotesSaveOutcome | void) => {
    if (!outcome) {
      releaseIfSettled();
      return;
    }
    if (outcome.status === "saved") {
      if (outcome.revision) baseRevisionRef.current = outcome.revision;
      releaseIfSettled();
    } else if (outcome.status === "conflict") {
      // Keep holding the refused text until the user chooses.
      void outcome.resolution.then((resolved) => {
        if (resolved.choice === "theirs") {
          adoptIncoming();
        } else {
          followOutcome(resolved.outcome);
        }
      });
    }
    // A failed save keeps the text held; the next edit saves it again.
  };

  const handleEditorChange = (newContent: string) => {
    setLocalNotes(newContent);

    if (saveTimeoutRef.current) {
      clearTimeout(saveTimeoutRef.current);
      saveTimeoutRef.current = null;
    }

    // The editor can report the notes exactly as they were saved: on load, or
    // after an edit is undone. Saving that would rewrite them for nothing.
    if (newContent === lastSavedNotes.current) {
      pendingSaveRef.current = null;
      releaseIfSettled();
      return;
    }

    holdRef.current = true;
    pendingSaveRef.current = () => {
      pendingSaveRef.current = null;
      saveTimeoutRef.current = null;
      lastSavedNotes.current = newContent;
      savesInFlightRef.current += 1;
      const request = Promise.resolve(onNotesChange(newContent, () => baseRevisionRef.current))
        .finally(() => {
          savesInFlightRef.current -= 1;
        });
      latestSaveRef.current = request;
      void request.then(followOutcome, () => releaseIfSettled());
      return request;
    };
    saveTimeoutRef.current = setTimeout(() => pendingSaveRef.current?.(), 1000);
  };
  const onEditorChange = useStableCallback(handleEditorChange);
  const flushSave = useStableCallback((): boolean | Promise<boolean> => {
    if (!holdRef.current && !pendingSaveRef.current && savesInFlightRef.current === 0) return true;
    if (saveTimeoutRef.current) {
      clearTimeout(saveTimeoutRef.current);
      saveTimeoutRef.current = null;
    }
    return Promise.resolve(pendingSaveRef.current?.() ?? latestSaveRef.current)
      .then((outcome) => !outcome || outcome.status === "saved", () => false);
  });
  useEffect(() => {
    onFlushReady?.(flushSave);
    return () => onFlushReady?.(null);
  }, [onFlushReady, flushSave]);

  // Initialise spell check service from user settings
  useEffect(() => {
    getSettings()
      .then((settings) => {
        const locale = settings.spellcheck_language || "en-GB";
        spellCheckService.initialise(locale);
      })
      .catch((err) =>
        console.error("[NotesView] Failed to load spell check settings:", err),
      );
  }, []);

  // Handle right-click on misspelt words
  useEffect(() => {
    if (!editor || editingDisabled) return;

    const handleContextMenu = (event: MouseEvent) => {
      const view = editor.view;
      const pos = view.posAtCoords({ left: event.clientX, top: event.clientY });
      if (!pos) return;

      const error = getSpellCheckErrorAtPos(view, pos.pos);
      if (!error) return;

      event.preventDefault();
      event.stopPropagation();

      const suggestions = spellCheckService.suggest(error.word);
      setSpellCheckMenu({
        x: event.clientX,
        y: event.clientY,
        word: error.word,
        suggestions,
        from: error.from,
        to: error.to,
      });
    };

    const editorDom = editor.view.dom;
    editorDom.addEventListener("contextmenu", handleContextMenu);
    return () =>
      editorDom.removeEventListener("contextmenu", handleContextMenu);
  }, [editor, editingDisabled]);

  // Calculate matches when findText or editor content changes
  useEffect(() => {
    if (!findText.trim() || !showSearch || !editor) {
      setMatches([]);
      setCurrentMatchIndex(-1);
      return;
    }

    const newMatches: { startIndex: number; length: number }[] = [];
    const doc = editor.state.doc;

    if (useRegex) {
      try {
        const flags = caseSensitive ? "gm" : "gim";
        const regex = new RegExp(findText, flags);

        doc.descendants((node, pos) => {
          if (!node.isText) return;

          const text = node.text || "";
          let match;
          while ((match = regex.exec(text)) !== null) {
            newMatches.push({
              startIndex: pos + match.index,
              length: match[0].length,
            });
            if (match.index === regex.lastIndex) regex.lastIndex++;
          }
        });
      } catch {
        /* ignore */
      }
    } else if (isFuzzy) {
      // Searches only text nodes to ensure exact position mapping.
      // This is a tradeoff for reliability of highlighting.
      doc.descendants((node, pos) => {
        if (!node.isText) return;
        const text = node.text || "";

        const fuse = new Fuse([{ text }], {
          keys: ["text"],
          includeMatches: true,
          threshold: 0.4,
          ignoreLocation: true,
          isCaseSensitive: caseSensitive,
        });

        const results = fuse.search(findText);
        results.forEach((result) => {
          if (result.matches) {
            result.matches.forEach((match) => {
              if (match.key === "text" && match.indices) {
                match.indices.forEach((range) => {
                  newMatches.push({
                    startIndex: pos + range[0],
                    length: range[1] - range[0] + 1,
                  });
                });
              }
            });
          }
        });
      });
    } else {
      // Exact match
      const search = caseSensitive ? findText : findText.toLowerCase();

      doc.descendants((node, pos) => {
        if (!node.isText) return;
        const text = node.text || "";
        const content = caseSensitive ? text : text.toLowerCase();

        let idx = 0;
        while (idx < content.length) {
          const found = content.indexOf(search, idx);
          if (found === -1) break;
          newMatches.push({
            startIndex: pos + found,
            length: search.length,
          });
          idx = found + 1;
        }
      });
    }

    // Sort by position
    newMatches.sort((a, b) => a.startIndex - b.startIndex);

    setMatches(newMatches);

    if (newMatches.length > 0) {
      if (currentMatchIndex === -1) setCurrentMatchIndex(0);
      else if (currentMatchIndex >= newMatches.length)
        setCurrentMatchIndex(newMatches.length - 1);
    } else {
      setCurrentMatchIndex(-1);
    }
    // currentMatchIndex is clamped here rather than depended on: listing it
    // would recompute every match on each next/previous step. Content changes
    // reach this effect through the editor instance.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [findText, showSearch, caseSensitive, isFuzzy, useRegex, editor]);

  // Sync matches with SearchExtension and handle scrolling
  useEffect(() => {
    if (!editor) return;

    // 1. Sync matches to the extension for highlighting.
    if (editor.commands.setSearchMatches) {
      editor.commands.setSearchMatches(matches, currentMatchIndex);
    }

    // 2. Scroll to Current Match
    // Use MutationObserver to ensure we scroll only after the decoration is actually in the DOM
    if (matches.length > 0 && currentMatchIndex !== -1) {
      const scrollToMatch = () => {
        const currentMatchElement =
          editor.view.dom.querySelector(".bg-action");
        if (currentMatchElement) {
          currentMatchElement.scrollIntoView({
            behavior: "smooth",
            block: "center",
          });
          return true;
        }
        return false;
      };

      // Try immediately
      if (scrollToMatch()) return;

      // If not found, wait for it
      const observer = new MutationObserver((mutations, obs) => {
        if (scrollToMatch()) {
          obs.disconnect();
        }
      });

      observer.observe(editor.view.dom, {
        childList: true,
        subtree: true,
        attributes: true,
        attributeFilter: ["class"],
      });

      // Safety timeout
      const timeoutId = setTimeout(() => {
        observer.disconnect();
      }, 2000);

      return () => {
        observer.disconnect();
        clearTimeout(timeoutId);
      };
    }
  }, [currentMatchIndex, matches, editor]);

  const nextMatch = () => {
    if (matches.length === 0) return;
    setCurrentMatchIndex((prev) => (prev + 1) % matches.length);
  };

  const prevMatch = () => {
    if (matches.length === 0) return;
    setCurrentMatchIndex(
      (prev) => (prev - 1 + matches.length) % matches.length,
    );
  };

  const handleFindReplaceSubmit = async () => {
    if (!findText || isSubmitting) return;
    setIsSubmitting(true);
    try {
      await onFindAndReplace(findText, replaceText, {
        caseSensitive,
        useRegex,
      });
      setFindText("");
      setReplaceText("");
      setShowReplace(false);
      setShowSearch(false);
    } finally {
      setIsSubmitting(false);
    }
  };

  const handleReplaceCurrent = async () => {
    if (
      matches.length === 0 ||
      currentMatchIndex === -1 ||
      isSubmitting ||
      !localNotes
    )
      return;

    const match = matches[currentMatchIndex];

    const prefix = localNotes.substring(0, match.startIndex);
    const suffix = localNotes.substring(match.startIndex + match.length);
    const newNotes = prefix + replaceText + suffix;

    setIsSubmitting(true);
    try {
      // Clear matches to avoid stale indices until recalculation
      setMatches([]);
      setCurrentMatchIndex(-1);
      handleEditorChange(newNotes);
    } finally {
      setIsSubmitting(false);
    }
  };

  return (
    <div id="meeting-notes" className="flex flex-col h-full relative min-h-0">
      {/* Toolbar */}
      <SurfaceBase data-ui-fill="card" kind="pane" className="bg-surface-card border-b-2 border-control-border shadow-card z-10 flex flex-col">
        {/* Row 1: Header & Global Actions */}
        <div className="px-3 md:px-6 py-3 flex flex-wrap items-center justify-between gap-2">
          {/* Formatting Toolbar */}
          <div className="flex flex-wrap items-center gap-1">
            {editor && !editingDisabled && (
              <>
                <ButtonBase
                  onClick={() => editor.chain().focus().toggleBold().run()}
                  disabled={!editor.can().chain().focus().toggleBold().run()}
                  className={`p-2 rounded hover:bg-surface-inset transition-colors ${editor.isActive("bold") ? "bg-surface-inset text-action-text" : "text-contrast-helper"}`}
                  title="Bold"
                >
                  <Bold className="w-4 h-4" />
                </ButtonBase>
                <ButtonBase
                  onClick={() => editor.chain().focus().toggleItalic().run()}
                  disabled={!editor.can().chain().focus().toggleItalic().run()}
                  className={`p-2 rounded hover:bg-surface-inset transition-colors ${editor.isActive("italic") ? "bg-surface-inset text-action-text" : "text-contrast-helper"}`}
                  title="Italic"
                >
                  <Italic className="w-4 h-4" />
                </ButtonBase>
                <ButtonBase
                  onClick={() => editor.chain().focus().toggleUnderline().run()}
                  disabled={
                    !editor.can().chain().focus().toggleUnderline().run()
                  }
                  className={`p-2 rounded hover:bg-surface-inset transition-colors ${editor.isActive("underline") ? "bg-surface-inset text-action-text" : "text-contrast-helper"}`}
                  title="Underline"
                >
                  <UnderlineIcon className="w-4 h-4" />
                </ButtonBase>
                <div className="w-px h-4 bg-surface-card mx-1" />
                <ButtonBase
                  onClick={() =>
                    editor.chain().focus().toggleBulletList().run()
                  }
                  className={`p-2 rounded hover:bg-surface-inset transition-colors ${editor.isActive("bulletList") ? "bg-surface-inset text-action-text" : "text-contrast-helper"}`}
                  title="Bullet List"
                >
                  <List className="w-4 h-4" />
                </ButtonBase>
                <ButtonBase
                  onClick={() =>
                    editor.chain().focus().toggleOrderedList().run()
                  }
                  className={`p-2 rounded hover:bg-surface-inset transition-colors ${editor.isActive("orderedList") ? "bg-surface-inset text-action-text" : "text-contrast-helper"}`}
                  title="Numbered List"
                >
                  <ListOrdered className="w-4 h-4" />
                </ButtonBase>
                <div className="w-px h-4 bg-surface-card mx-1" />
                <ButtonBase
                  onClick={() => {
                    const previousUrl = editor.getAttributes("link").href;
                    setLinkModalUrl(previousUrl || "");
                    setIsLinkModalOpen(true);
                  }}
                  className={`p-2 rounded hover:bg-surface-inset transition-colors ${editor.isActive("link") ? "bg-surface-inset text-action-text" : "text-contrast-helper"}`}
                  title="Link"
                >
                  <LinkIcon className="w-4 h-4" />
                </ButtonBase>
                <TableMenu editor={editor} />
              </>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-1">
            {/* Segmented control. items-stretch so the picker matches the main
                button's height: its icon is shorter than the button's text line,
                so equal padding alone leaves the two a few pixels apart. */}
            {canGenerate ? (
              <NotesGenerationControl
                label={generateNotesLabel}
                isGenerating={isGenerating}
                step={generatingStep}
                onGenerate={onGenerateNotes}
                onCancel={onCancelNotes}
                notesRunId={notesRunId}
                activeTemplateId={activeTemplateId}
                fixedTemplate={fixedTemplate}
              />
            ) : null}
            <div className="w-px h-4 bg-surface-card mx-1" />
            {!editingDisabled && <><ButtonBase
              onClick={localHistory ? () => editor?.chain().focus().undo().run() : onUndo}
              disabled={localHistory ? !editor?.can().undo() : !canUndo}
              className="p-2 text-contrast-helper hover:text-contrast-muted rounded-md hover:bg-surface-inset transition-colors disabled:opacity-30 disabled:cursor-not-allowed"
              title="Undo"
            >
              <Undo2 className="w-4 h-4" />
            </ButtonBase>
            <ButtonBase
              onClick={localHistory ? () => editor?.chain().focus().redo().run() : onRedo}
              disabled={localHistory ? !editor?.can().redo() : !canRedo}
              className="p-2 text-contrast-helper hover:text-contrast-muted rounded-md hover:bg-surface-inset transition-colors disabled:opacity-30 disabled:cursor-not-allowed"
              title="Redo"
            >
              <Redo2 className="w-4 h-4" />
            </ButtonBase></>}
            <div className="w-px h-4 bg-surface-card mx-1" />
            <ButtonBase
              onClick={() => {
                if (!disableExport) onExport();
              }}
              disabled={disableExport}
              className="p-2 text-contrast-helper hover:text-contrast-muted rounded-md hover:bg-surface-inset transition-colors disabled:cursor-not-allowed disabled:opacity-50"
              title="Export Notes"
            >
              <Download className="w-4 h-4" />
            </ButtonBase>
            <ButtonBase
              onClick={() => {
                const newState = !showSearch;
                setShowSearch(newState);
                if (!newState) setShowReplace(false);
              }}
              className={`p-2 rounded-md transition-colors ${showSearch && !showReplace ? "bg-action-tint text-action-text" : "text-contrast-helper hover:bg-surface-inset hover:text-action-text"}`}
              title="Search"
            >
              <Search className="w-4 h-4" />
            </ButtonBase>
            {!editingDisabled && <ButtonBase
              onClick={() => {
                if (showReplace) {
                  setShowReplace(false);
                  setShowSearch(false);
                } else {
                  setShowReplace(true);
                  setShowSearch(true);
                }
              }}
              className={`p-2 rounded-md transition-colors ${showReplace ? "bg-action-tint text-action-text" : "text-contrast-helper hover:bg-surface-inset hover:text-action-text"}`}
              title="Find & Replace"
            >
              <ArrowRightLeft className="w-4 h-4" />
            </ButtonBase>}
          </div>
        </div>

        {/* Row 2: Search & Replace Controls */}
        {(showSearch || showReplace) && (
          <div className="px-3 md:px-6 pb-3 flex flex-wrap items-center gap-2 animate-in fade-in slide-in-from-top-2 duration-200 border-t border-control-border pt-3">
            <div className="relative min-w-40 flex-[1_1_11rem]">
              <Search className="absolute left-2 top-1/2 -translate-y-1/2 w-4 h-4 text-contrast-icon-muted" />
              <InputBase
                data-ui-fill="inset"
                data-ui-border="full"
                placeholder="Find..."
                value={findText}
                onChange={(e) => setFindText(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !isImeComposing(e)) {
                    if (e.shiftKey) prevMatch();
                    else nextMatch();
                  }
                }}
                className="w-full pl-8 pr-28 py-1.5 text-sm rounded-md border border-control-border bg-surface-inset focus:ring-2 focus:ring-action outline-none min-w-0"
                autoFocus
              />
              {matches.length > 0 && (
                <SurfaceBase data-ui-fill="card" kind="pane" className="absolute right-1 top-1/2 -translate-y-1/2 flex items-center gap-1 text-xs text-contrast-helper whitespace-nowrap bg-surface-card rounded px-1">
                  <span>
                    {currentMatchIndex + 1} of {matches.length}
                  </span>
                  <ButtonBase
                    onClick={prevMatch}
                    className="p-1 hover:bg-surface-inset rounded"
                  >
                    <ChevronUp className="w-3 h-3" />
                  </ButtonBase>
                  <ButtonBase
                    onClick={nextMatch}
                    className="p-1 hover:bg-surface-inset rounded"
                  >
                    <ChevronDown className="w-3 h-3" />
                  </ButtonBase>
                </SurfaceBase>
              )}
            </div>
            {showReplace && (
              <div className="relative min-w-40 flex-[1_1_11rem]">
                <ArrowRightLeft className="absolute left-2 top-1/2 -translate-y-1/2 w-4 h-4 text-contrast-icon-muted" />
                <InputBase
                  data-ui-fill="inset"
                  data-ui-border="full"
                  placeholder="Replace..."
                  value={replaceText}
                  onChange={(e) => setReplaceText(e.target.value)}
                  className="w-full pl-8 pr-2 py-1.5 text-sm rounded-md border border-control-border bg-surface-inset focus:ring-2 focus:ring-action outline-none min-w-0"
                />
              </div>
            )}
            {showReplace && (
              <div className="flex flex-wrap items-center gap-2">
                {/* Settings Toggle */}
                <div className="relative">
                  <ButtonBase
                    onClick={() => setShowSettings(!showSettings)}
                    className={`p-1.5 rounded-md transition-colors ${showSettings ? "bg-action-tint text-action-text" : "text-contrast-helper hover:bg-surface-inset hover:text-contrast-muted"}`}
                    title="Advanced Search Settings"
                  >
                    <Settings className="w-4 h-4" />
                  </ButtonBase>

                  {/* Settings Dropdown */}
                  {showSettings && (
                    <>
                      <div
                        className="fixed inset-0 z-[var(--z-dropdown)]"
                        onClick={() => setShowSettings(false)}
                      />
                      <SurfaceBase data-ui-fill="card" data-ui-border="full" kind="float" className="absolute right-0 top-full mt-2 w-48 bg-surface-card rounded-lg shadow-float border border-surface-border p-2 z-[var(--z-dropdown)] flex flex-col gap-1">
                        <div className="text-xs font-semibold text-contrast-icon-muted px-2 py-1 mb-1 border-b border-surface-border">
                          Search Options
                        </div>
                        <label className="flex items-center gap-2 px-2 py-1.5 hover:bg-surface-inset rounded cursor-pointer">
                          <InputBase
                            type="checkbox"
                            checked={caseSensitive}
                            onChange={(e) => setCaseSensitive(e.target.checked)}
                            className="rounded border-control-border text-action-text focus:ring-action w-4 h-4"
                          />
                          <span className="text-sm text-contrast-muted">
                            Case Sensitive
                          </span>
                        </label>
                        <label className="flex items-center gap-2 px-2 py-1.5 hover:bg-surface-inset rounded cursor-pointer">
                          <InputBase
                            type="checkbox"
                            checked={isFuzzy}
                            onChange={(e) => {
                              setIsFuzzy(e.target.checked);
                              if (e.target.checked) setUseRegex(false);
                            }}
                            className="rounded border-control-border text-action-text focus:ring-action w-4 h-4"
                          />
                          <span className="text-sm text-contrast-muted">
                            Fuzzy Match
                          </span>
                        </label>
                        <label className="flex items-center gap-2 px-2 py-1.5 hover:bg-surface-inset rounded cursor-pointer">
                          <InputBase
                            type="checkbox"
                            checked={useRegex}
                            onChange={(e) => {
                              setUseRegex(e.target.checked);
                              if (e.target.checked) setIsFuzzy(false);
                            }}
                            className="rounded border-control-border text-action-text focus:ring-action w-4 h-4"
                          />
                          <span className="text-sm text-contrast-muted">
                            Regex
                          </span>
                        </label>
                      </SurfaceBase>
                    </>
                  )}
                </div>

                <div className="w-px h-4 bg-surface-card mx-1" />

                <ButtonBase
                  data-ui-fill="inset"
                  data-ui-hover="inset"
                  data-ui-border="full" chrome="action"
                  onClick={nextMatch}
                  disabled={matches.length === 0}
                  className="px-3 py-1.5 bg-surface-inset text-contrast-muted text-sm rounded-md hover:bg-surface-inset disabled:opacity-50 disabled:cursor-not-allowed whitespace-nowrap shadow-card border border-surface-border"
                >
                  Find Next
                </ButtonBase>
                <ButtonBase
                  data-ui-fill="inset"
                  data-ui-hover="inset"
                  data-ui-border="full" chrome="action"
                  {...loadingButtonProps(isSubmitting, matches.length === 0, handleReplaceCurrent)}
                  className="px-3 py-1.5 bg-surface-inset text-contrast-muted text-sm rounded-md hover:bg-surface-inset disabled:opacity-50 disabled:cursor-not-allowed whitespace-nowrap shadow-card border border-surface-border aria-disabled:opacity-50 aria-disabled:cursor-not-allowed"
                >
                  Replace
                </ButtonBase>
                <ButtonBase
                  data-ui-fill="action"
                  data-ui-hover="action-hover" chrome="action"
                  {...loadingButtonProps(isSubmitting, !findText, handleFindReplaceSubmit)}
                  className="px-3 py-1.5 bg-action text-action-on text-sm rounded-md hover:bg-action-hover disabled:opacity-50 disabled:cursor-not-allowed whitespace-nowrap shadow-card aria-disabled:opacity-50 aria-disabled:cursor-not-allowed"
                >
                  Replace All
                </ButtonBase>
              </div>
            )}
          </div>
        )}
      </SurfaceBase>

      {/* Notes Content */}
      <div className="relative flex-1 overflow-y-auto min-h-0">
        {localNotes || isGenerating ? (
          <div className="relative h-full">
            <NotesEditor
              content={localNotes}
              onChange={onEditorChange}
              onEditorReady={setEditor}
              // The public demo cannot save, so its notes are read-only, as
              // they are for someone the meeting is shared with to view.
              editable={!DEMO_MODE && !editingDisabled}
            />
          </div>
        ) : (
          <div className="flex flex-col items-center justify-center h-full text-center text-contrast-helper">
            <Sparkles className="w-12 h-12 mb-4 opacity-20" />
            <p className="text-lg mb-2">No meeting notes yet</p>
            {canGenerate ? (
            <>
            <p className="text-sm mb-4">
              Click &quot;Generate Notes&quot; to create AI-powered meeting
              notes from the transcript.
            </p>
            <ButtonBase
              data-ui-fill="action"
              data-ui-hover="action-hover" chrome="action"
              {...loadingButtonProps(isGenerating, undefined, () => onGenerateNotes())}
              className="flex items-center gap-2 px-4 py-2 bg-action text-action-on rounded-md hover:bg-action-hover disabled:opacity-50 disabled:cursor-not-allowed transition-colors aria-disabled:opacity-50 aria-disabled:cursor-not-allowed"
            >
              {isGenerating ? (
                <Loader2 className="w-4 h-4 animate-spin" />
              ) : (
                <Sparkles className="w-4 h-4" />
              )}
              {isGenerating ? "Generating..." : generateNotesLabel}
            </ButtonBase>
            </>
            ) : (
              <p className="text-sm mb-4">The meeting&apos;s owner has not generated notes yet.</p>
            )}
          </div>
        )}
      </div>

      <LinkModal
        isOpen={isLinkModalOpen && !editingDisabled}
        onClose={() => setIsLinkModalOpen(false)}
        initialUrl={linkModalUrl}
        onSubmit={(url) => {
          if (!editor) return;
          if (url === "") {
            editor.chain().focus().extendMarkRange("link").unsetLink().run();
            return;
          }
          editor
            .chain()
            .focus()
            .extendMarkRange("link")
            .setLink({ href: url })
            .run();
        }}
      />

      {/* Spell Check Context Menu */}
      {!editingDisabled && spellCheckMenu && (
        <SpellCheckContextMenu
          x={spellCheckMenu.x}
          y={spellCheckMenu.y}
          suggestions={spellCheckMenu.suggestions}
          onCorrect={(replacement) => {
            if (!editor) return;
            editor
              .chain()
              .focus()
              .command(({ tr }) => {
                tr.replaceWith(
                  spellCheckMenu.from,
                  spellCheckMenu.to,
                  editor.state.schema.text(replacement),
                );
                return true;
              })
              .run();
            setSpellCheckMenu(null);
          }}
          onAddToDictionary={() => {
            spellCheckService.addToPersonalDictionary(spellCheckMenu.word);
            setSpellCheckMenu(null);
          }}
          onIgnore={() => {
            spellCheckService.addToIgnored(spellCheckMenu.word);
            setSpellCheckMenu(null);
          }}
          onClose={() => setSpellCheckMenu(null)}
        />
      )}
    </div>
  );
}
