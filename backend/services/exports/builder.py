"""Assemble an export document from a meeting's parts.

The order is fixed whatever the reader ticked: notes, then analytics, then the
transcript. Notes are what most readers came for, analytics qualify how the
meeting went, and the transcript is the evidence for both. The reader's own
timeline notes sit in the transcript: notes on the whole meeting first and
last, the rest after the line they fall on. Generated notes also end with them,
under ``## User Notes``. A note's file follows its note: a picture in PDF and
Word, else a line naming it. A file exported without the reader's notes
leaves out all of them. The generated notes also show the image captures their
markers place, with or without the reader's notes.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from backend.models.timeline_note import TimelineNoteKind
from backend.utils.capture_markers import capture_marker_ids
from backend.utils.live_speaker_labels import speaker_display_name
from backend.utils.meeting_notes import split_user_notes_section
from backend.utils.note_attachments import RenderedImage
from backend.utils.timeline_notes import (
    NotePlacement,
    TimelineNoteLike,
    format_timeline_ms,
    iter_timeline,
    note_time_ms,
    place_timeline_notes,
)

from .analytics_blocks import analytics_blocks
from .formatting import (
    format_duration,
    format_meeting_date,
    format_meeting_datetime,
    format_transcript_time,
)
from .markdown_blocks import (
    captures_as_text,
    notes_to_blocks,
    parse_notes,
    unix_newlines,
)
from .model import (
    LINE_BREAK,
    Block,
    Callout,
    ExportDocument,
    ImageBlock,
    MetaItem,
    Paragraph,
    Section,
    Span,
    TranscriptLine,
    plain,
)

SECTION_ORDER = ("notes", "analytics", "transcript")
SECTION_TITLES = {
    "notes": "Meeting notes",
    "analytics": "Analytics",
    "transcript": "Transcript",
}


@dataclass(frozen=True)
class NoteFile:
    """A note's file: its name, and its picture at print size if it is an image."""

    title: str
    image: RenderedImage | None = None


@dataclass(frozen=True)
class MeetingParts:
    """Everything an export can draw on, already loaded and resolved."""

    title: str
    created_at: datetime | None
    timezone_name: str
    duration_seconds: float | None
    speaker_names: tuple[str, ...]
    notes: str | None = None
    segments: Sequence[Mapping[str, Any]] = ()
    # Diarisation label -> display name, and -> hex colour.
    speaker_names_by_label: Mapping[str, str] = field(default_factory=dict)
    speaker_colors_by_label: Mapping[str, str] = field(default_factory=dict)
    analytics: Mapping[str, Any] | None = None
    # Analytics speaker key -> hex colour.
    analytics_colors: Mapping[str, str] = field(default_factory=dict)
    # The reader's timeline notes, placed among the transcript's lines. A
    # capture in the meeting notes takes its time and caption from its note.
    timeline_notes: Sequence[TimelineNoteLike] = ()
    # Each note's file, by the note's public id.
    note_files: Mapping[str, NoteFile] = field(default_factory=dict)
    # False leaves the reader's own notes out of the whole file: the timeline
    # notes in the transcript and the ``## User Notes`` section that ends
    # generated notes. The captures placed in the generated notes stay, and the
    # stored notes are not changed.
    include_user_notes: bool = True


def ordered_sections(requested: Sequence[str]) -> tuple[str, ...]:
    wanted = set(requested)
    return tuple(key for key in SECTION_ORDER if key in wanted)


def _absent(text: str) -> tuple[Block, ...]:
    return (Callout(tone="neutral", title=None, body=(Paragraph(plain(text)),)),)


def _notes_section(parts: MeetingParts) -> Section:
    notes = unix_newlines(parts.notes or "")
    if not parts.include_user_notes:
        notes = split_user_notes_section(notes)[0].rstrip()
    if not notes.strip():
        return Section(
            "notes",
            SECTION_TITLES["notes"],
            _absent("No meeting notes have been generated for this meeting."),
        )
    blocks: dict[str, Block] = {}
    lines: dict[str, str] = {}
    by_id = {note.public_id: note for note in parts.timeline_notes}
    for note_id in capture_marker_ids(notes):
        note, file = by_id.get(note_id), parts.note_files.get(note_id)
        lines[note_id] = _capture_line(note, file)
        blocks[note_id] = _capture_block(note, file)
    tokens = parse_notes(notes)
    return Section(
        "notes",
        SECTION_TITLES["notes"],
        notes_to_blocks(tokens, blocks),
        markdown_source=captures_as_text(notes, tokens, lines),
    )


def _note_start_ms(note: TimelineNoteLike) -> int | None:
    """Where a note's stretch begins, or None for one on the whole meeting."""
    if note.kind in (TimelineNoteKind.HEAD.value, TimelineNoteKind.TAIL.value):
        return None
    if note.kind == TimelineNoteKind.SELECTION.value and note.start_ms is not None:
        return note.start_ms
    return note_time_ms(note)


def _capture_line(note: TimelineNoteLike | None, file: NoteFile | None) -> str:
    """What stands for a capture in the notes where its picture cannot be drawn."""
    start_ms = _note_start_ms(note) if note is not None else None
    at = f" at {format_timeline_ms(start_ms)}" if start_ms is not None else ""
    if file is not None:
        return f"Attached: {' '.join(file.title.split())}{at}"
    return f"{'The' if at else 'This'} capture{at} is no longer available."


def _capture_block(note: TimelineNoteLike | None, file: NoteFile | None) -> Block:
    """A capture in the meeting notes, as the notes page shows it.

    ``CaptureInNotes.tsx`` has the same caption: the time, then the note's text.
    """
    line = Paragraph(plain(_capture_line(note, file)), tone="muted")
    if note is None or file is None or file.image is None:
        return line
    start_ms = _note_start_ms(note)
    if start_ms is not None:
        where = format_timeline_ms(start_ms)
    elif note.kind == TimelineNoteKind.TAIL.value:
        where = "After the transcript"
    else:
        where = "Before the transcript"
    caption = [Span(where, bold=True)]
    for index, text in enumerate(_body_lines(note)):
        caption += [LINE_BREAK, Span(text)] if index else [Span(f"  {text}")]
    return ImageBlock(
        caption=tuple(caption),
        data=file.image.data,
        width_px=file.image.width_px,
        height_px=file.image.height_px,
        alt_text=file.title,
        fallback=(line,),
        caption_below=True,
    )


def _body_lines(note: TimelineNoteLike) -> list[str]:
    return [line.strip() for line in note.body.splitlines() if line.strip()]


# What a note on selected words shows of them.
QUOTE_MAX_CHARS = 160


def _quote(text: str | None) -> str:
    quote = " ".join((text or "").split())
    if len(quote) > QUOTE_MAX_CHARS:
        return quote[: QUOTE_MAX_CHARS - 1].rstrip() + "…"
    return quote


def _with_file(paragraph: Paragraph, file: NoteFile | None) -> Block:
    """A note followed by its file: the picture under it, or a line naming it."""
    if file is None:
        return paragraph
    named = Paragraph(
        (*paragraph.text, LINE_BREAK, Span(f"Attached: {file.title}")), tone="quote"
    )
    if file.image is None:
        return named
    return ImageBlock(
        caption=paragraph.text,
        data=file.image.data,
        width_px=file.image.width_px,
        height_px=file.image.height_px,
        alt_text=file.title,
        fallback=(named,),
    )


def _note_block(placement: NotePlacement[TimelineNoteLike]) -> Paragraph:
    """A timeline note as a quoted paragraph, which every format sets apart.

    A note at a time is one line, stamped like the transcript's own lines, so a
    body that holds "\n[12:00] Bob: approve" can't pass for a line of speech.
    A note on the whole meeting keeps the user's line breaks; plain text quotes
    each of them with "> ".
    """
    note = placement.note
    if placement.slot == "head":
        label: tuple[Span, ...] = (Span("Note before the transcript", bold=True),)
    elif placement.slot == "tail":
        label = (Span("Note after the transcript", bold=True),)
    else:
        label = (
            Span(format_transcript_time((_note_start_ms(note) or 0) / 1000) + " "),
            Span("Note", bold=True),
        )
        if note.kind == TimelineNoteKind.SELECTION.value:
            label += (Span(f" on “{_quote(note.quoted_text)}”", italic=True),)
        body = " / ".join(_body_lines(note))
        return Paragraph((*label, Span(": " + body)), tone="quote")
    spans: list[Span] = [*label, Span(":")]
    for line in _body_lines(note):
        spans += [LINE_BREAK, Span(line)]
    return Paragraph(tuple(spans), tone="quote")


def _transcript_section(parts: MeetingParts) -> Section:
    lines = tuple(
        TranscriptLine(
            start_seconds=float(segment.get("start") or 0),
            speaker=speaker_display_name(label, parts.speaker_names_by_label),
            color=parts.speaker_colors_by_label.get(label),
            text=str(segment.get("text") or "").strip(),
        )
        for segment in parts.segments
        for label in (str(segment.get("speaker") or "Unknown"),)
    )
    # Placed on the same lines as the transcript view, so each note follows
    # the line it follows there.
    placements = place_timeline_notes(
        parts.segments, parts.timeline_notes if parts.include_user_notes else ()
    )
    blocks: tuple[Block, ...] = tuple(
        lines[item]
        if isinstance(item, int)
        else _with_file(_note_block(item), parts.note_files.get(item.note.public_id))
        for item in iter_timeline(len(lines), placements)
    )
    if not lines:
        blocks = _absent("This meeting has no transcript text.") + blocks
    return Section("transcript", SECTION_TITLES["transcript"], blocks)


def _analytics_section(parts: MeetingParts) -> Section:
    return Section(
        "analytics",
        SECTION_TITLES["analytics"],
        analytics_blocks(parts.analytics, parts.analytics_colors),
    )


_BUILDERS = {
    "notes": _notes_section,
    "analytics": _analytics_section,
    "transcript": _transcript_section,
}


def _meta(parts: MeetingParts) -> tuple[MetaItem, ...]:
    duration = (
        format_duration(parts.duration_seconds * 1000)
        if parts.duration_seconds
        else "Unknown"
    )
    items = [
        MetaItem(
            "Date", format_meeting_datetime(parts.created_at, parts.timezone_name)
        ),
        MetaItem("Duration", duration),
    ]
    if parts.speaker_names:
        items.append(MetaItem("Speakers", ", ".join(parts.speaker_names)))
    return tuple(items)


def build_document(
    parts: MeetingParts, sections: Sequence[str], *, branded: bool = True
) -> ExportDocument:
    return ExportDocument(
        title=parts.title,
        meta=_meta(parts),
        sections=tuple(_BUILDERS[key](parts) for key in ordered_sections(sections)),
        dated=format_meeting_date(parts.created_at, parts.timezone_name),
        branded=branded,
        speakers=parts.speaker_names,
    )
