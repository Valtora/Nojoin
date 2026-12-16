'use client';

import { SurfaceBase } from '@/components/ui/SurfaceBase';
import { useEditor, EditorContent, Editor } from '@tiptap/react';
import StarterKit from '@tiptap/starter-kit';
import { TableKit } from '@tiptap/extension-table';
import { Markdown } from 'tiptap-markdown';
import { useEffect, useRef } from 'react';

import { NotesEditableContext } from '@/components/notes/CaptureInNotes';
import { CaptureNode, NotesDocument } from '@/components/notes/captureNode';
import { SafeLink } from '@/lib/SafeLink';
import { SearchExtension } from '@/lib/SearchExtension';
import { SpellCheckExtension } from '@/lib/SpellCheckExtension';
import { TableKeymap } from '@/lib/TableKeymap';

interface RichTextEditorProps {
  content: string;
  onChange: (content: string) => void;
  editable?: boolean;
  onEditorReady?: (editor: Editor) => void;
  /** The editor's accessible name (issue #856). */
  label?: string;
}

type MarkdownStorageEditor = Editor & {
  storage: {
    markdown: {
      getMarkdown(): string;
    };
  };
};

function getMarkdown(editor: Editor): string {
  return (editor as MarkdownStorageEditor).storage.markdown.getMarkdown();
}

export default function RichTextEditor({
  content, onChange, editable = true, onEditorReady, label = "Meeting notes",
}: RichTextEditorProps) {
  // The Markdown of the document as loaded or last reported. Loading emits
  // updates that change nothing a user wrote (a re-serialised setContent, a
  // table normalised on mount), and NotesView autosaves every update, so an
  // update whose Markdown matches this is not passed on.
  const reported = useRef<string | null>(null);
  // Read by the attributes below, which ProseMirror recomputes on every view
  // update, setEditable's included.
  const readOnly = useRef(!editable);

  const editor = useEditor({
    // The CSP refuses the style tag Tiptap would inject; the base rules are in
    // globals.css (#501).
    injectCSS: false,
    immediatelyRender: false,
    extensions: [
      // StarterKit includes Link and Underline. Its Link is switched off for
      // SafeLink, so a link mark is registered once: two copies ran their
      // plugins twice (#621). Its document gives way to the notes' own, which
      // also takes the image captures placed between blocks (#1242).
      StarterKit.configure({ link: false, document: false }),
      NotesDocument,
      CaptureNode,
      SafeLink.configure({
        autolink: true,
        linkOnPaste: true,
        HTMLAttributes: {
          class: 'text-status-info-fg underline hover:text-status-info-fg cursor-pointer',
        },
      }),
      // Registering the table nodes is what makes Markdown tables survive a
      // load: without them ProseMirror discards the table structure and
      // flattens every cell into one run-on paragraph, which the notes
      // autosave then writes back over the original.
      TableKit.configure({ table: { resizable: true } }),
      TableKeymap,
      Markdown,
      SearchExtension,
      SpellCheckExtension,
    ],
    content: content,
    editable: editable,
    onUpdate: ({ editor }) => {
      const markdown = getMarkdown(editor);
      if (markdown === reported.current) {
        return;
      }
      reported.current = markdown;
      onChange(markdown);
    },
    onCreate: ({ editor }) => {
      reported.current = getMarkdown(editor);
      onEditorReady?.(editor);
    },
    editorProps: {
      // A name for the textbox role Tiptap gives the editor, and whether it
      // takes input, so assistive technology does not announce an unnamed
      // text box (issue #856).
      attributes: () => ({
        class: 'prose prose-gray dark:prose-invert max-w-none focus:outline-none min-h-full p-6',
        spellcheck: 'false',
        'aria-label': label,
        'aria-readonly': readOnly.current ? 'true' : 'false',
      }),
    },
  });

  // Update content if it changes externally (e.g. reset). Whitespace around
  // the Markdown is not a change: the editor's ends in a newline when the
  // notes end with a table, and NotesView trims the notes a save sends back.
  // Replacing the document for that moved the caret to the end of the last
  // table cell just after an edit (#1074).
  useEffect(() => {
    if (!editor) {
      return;
    }
    // Tiptap calls onCreate a tick after these effects, and setEditable below
    // emits an update on mount, so the loaded Markdown is recorded here first
    // or that update would reach the autosave as an edit.
    reported.current ??= getMarkdown(editor);
    if (content.trim() !== getMarkdown(editor).trim()) {
      editor.commands.setContent(content, { emitUpdate: false });
      reported.current = getMarkdown(editor);
    }
  }, [content, editor]);

  // Update editable state
  useEffect(() => {
    if (editor) {
      readOnly.current = !editable;
      editor.setEditable(editable);
    }
  }, [editable, editor]);

  if (!editor) {
    return null;
  }

  return (
    // The editor is the notes tab's scroller. It is a column so the content
    // fills it when short (the ProseMirror root is min-h-full, so a click
    // anywhere still lands in the editor) and grows past it when long, and
    // the clearance padding is room after long notes, never extra height
    // for short ones.
    <SurfaceBase data-ui-fill="card" kind="pane" className="relative flex h-full w-full flex-col overflow-y-auto bg-surface-card pb-clear-floating-0">
      <NotesEditableContext.Provider value={editable}>
        <EditorContent editor={editor} className="flex-1" />
      </NotesEditableContext.Provider>
    </SurfaceBase>
  );
}
