"""Exports as documents: what each format says, in what order, and how it is branded.

Covers the shared pipeline added for issue #419. The formatting and delivery
reading tests pin parity with the Analytics tab, whose TypeScript the export
modules port: if one of these fails after a frontend change, change both.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from datetime import datetime
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pdfplumber
import pytest
from docx import Document
from docx.oxml.ns import qn
from markdown_it import MarkdownIt
from PIL import Image
from reportlab.platypus import KeepTogether

from backend.models.timeline_note import TimelineNote
from backend.services.exports import build_document, render, theme
from backend.services.exports.analytics_blocks import overlap_blocks
from backend.services.exports.builder import NoteFile
from backend.services.exports.charts import Scene, TextShape
from backend.services.exports.delivery_readings import (
    build_delivery_readings,
    pace_band,
)
from backend.services.exports.docx_fonts import OBFUSCATED_FONT_CONTENT_TYPE, obfuscate
from backend.services.exports.formatting import (
    format_duration,
    format_latency,
    format_meeting_datetime,
    format_share,
    format_timestamp,
)
from backend.services.exports.markdown_blocks import (
    notes_to_blocks,
    parse_notes,
    realign_markdown_tables,
)
from backend.services.exports.model import (
    IMAGE_MAX_HEIGHT_PT,
    ImageBlock,
    Paragraph,
    inline_text,
    plain,
)
from backend.services.exports.paint import paint_png
from backend.services.exports.render_docx import xml_safe
from backend.services.exports.render_pdf import ChartFlowable, _StoryBuilder, _Styles
from backend.services.exports.speaker_colors import (
    analytics_speaker_colors,
    parse_client_colors,
    resolve_label_colors,
)
from backend.services.exports.theme import (
    CHART_OTHER,
    CHART_SLOTS,
    SPEAKER_PALETTE,
    contrast_on_white,
    readable_on_white,
)
from backend.tests.export_fixtures import (
    analytics_payload,
    exported_text,
    meeting_parts,
)
from backend.utils.capture_markers import capture_marker
from backend.utils.note_attachments import RenderedImage

ALL_SECTIONS = ["transcript", "analytics", "notes"]
MARKER_CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "capture_marker_cases.json").read_text()
)


def _txt(parts=None, sections=ALL_SECTIONS, *, branded=True) -> str:
    document = build_document(parts or meeting_parts(), sections, branded=branded)
    return render(document, "txt").decode("utf-8")


def _pdf_text(parts=None, sections=ALL_SECTIONS, *, branded=True) -> str:
    payload = render(
        build_document(parts or meeting_parts(), sections, branded=branded), "pdf"
    )
    with pdfplumber.open(BytesIO(payload)) as document:
        return "\n".join(page.extract_text() for page in document.pages)


def _pdf_link_targets(*, branded: bool) -> set[str]:
    """Every link annotation's URI across the PDF's pages."""
    payload = render(build_document(meeting_parts(), ["notes"], branded=branded), "pdf")
    with pdfplumber.open(BytesIO(payload)) as document:
        return {
            link["uri"]
            for page in document.pages
            for link in page.hyperlinks
            if link.get("uri")
        }


# -- order and structure -------------------------------------------------------


def test_sections_follow_notes_analytics_transcript_whatever_the_request_order() -> (
    None
):
    document = build_document(meeting_parts(), ["transcript", "analytics", "notes"])

    assert [section.key for section in document.sections] == [
        "notes",
        "analytics",
        "transcript",
    ]


def test_unrequested_sections_are_left_out() -> None:
    text = _txt(sections=["notes"])

    assert "MEETING NOTES" in text
    assert "ANALYTICS" not in text
    assert "TRANSCRIPT" not in text


def _picture(width: int = 1280, height: int = 720) -> RenderedImage:
    buffer = BytesIO()
    Image.new("RGB", (width, height), (30, 90, 160)).save(buffer, format="JPEG")
    return RenderedImage(buffer.getvalue(), width, height)


def _note(number: int, body: str = "Budget slide", **fields) -> TimelineNote:
    values = {"kind": "point", "anchor_ms": number * 60_000 + 5_000, **fields}
    return TimelineNote(
        public_id=f"00000000-0000-4000-8000-{number:012d}",
        recording_id=7,
        body=body,
        created_at=datetime(2026, 7, 26, 10, number),
        **values,
    )


def _marker(note: TimelineNote) -> str:
    return capture_marker(note.public_id)


def _with_captures(notes: str, *captures, **overrides):
    """A meeting whose notes hold markers; ``captures`` are (note, file) pairs."""
    return meeting_parts(
        notes=notes,
        timeline_notes=tuple(note for note, _ in captures),
        note_files={note.public_id: file for note, file in captures if file},
        **overrides,
    )


def test_a_capture_is_drawn_where_its_marker_stands() -> None:
    slide, chart = _note(1), _note(2, "Costs\nby quarter")
    notes = (
        f"## Fees\n\nThey rose.\n{_marker(slide)}\n| A | B |\n| --- | --- |\n| 1 | 2 |\n"
        f"{_marker(chart)}\n\n## Next steps\n\n- Call Anna"
    )
    files = [(slide, NoteFile("slide.png", _picture())), (chart, NoteFile("c.png"))]
    parts = _with_captures(notes, *files)

    section = build_document(parts, ["notes"]).sections[0]

    assert [type(block).__name__ for block in section.blocks] == [
        "Heading",
        "Paragraph",
        "ImageBlock",
        "Table",
        "Paragraph",
        "Heading",
        "ListBlock",
    ]
    image = section.blocks[2]
    assert isinstance(image, ImageBlock) and image.caption_below
    assert inline_text(image.caption) == "01:05  Budget slide"
    # Plain text has a line in each place, clear of the text and table around it.
    assert (
        "They rose.\n\nAttached: slide.png at 01:05\n\n"
        "| A   | B   |\n| --- | --- |\n| 1   | 2   |\n\n"
        "Attached: c.png at 02:05\n\n## Next steps"
    ) in _txt(parts, ["notes"])


def test_pdf_and_docx_draw_the_caption_under_the_picture() -> None:
    note = _note(1, "Budget slide\nsecond line")
    parts = _with_captures(
        f"## Fees\n\nThey rose.\n\n{_marker(note)}\n\nThen fell.",
        (note, NoteFile("slide.png", _picture())),
    )
    document = build_document(parts, ["notes"])

    with pdfplumber.open(BytesIO(render(document, "pdf"))) as pdf:
        page = pdf.pages[0]
        picture = max(page.images, key=lambda image: image["width"])
        tops = {
            word["text"]: word["top"]
            for word in page.extract_words()
            if word["text"] in {"rose.", "01:05", "second", "Then"}
        }
    word = Document(BytesIO(render(document, "docx")))
    drawn = next(i for i, p in enumerate(word.paragraphs) if p._p.xpath(".//pic:pic"))

    assert tops["rose."] < picture["top"]
    assert picture["bottom"] < tops["01:05"] < tops["second"] < tops["Then"]
    assert word.paragraphs[drawn - 1].text == "They rose."
    assert word.paragraphs[drawn].paragraph_format.keep_with_next
    assert word.paragraphs[drawn + 1].text == "01:05  Budget slide\nsecond line"


@pytest.mark.parametrize("export_format", ["txt", "pdf", "docx"])
def test_a_capture_that_cannot_be_drawn_is_a_line_of_text(export_format: str) -> None:
    unreadable, captioned, deleted = _note(1), _note(2), _note(3)
    whole_meeting = _note(4, kind="head", anchor_ms=None)
    marked = (unreadable, captioned, deleted, whole_meeting)
    parts = _with_captures(
        "## Captures\n\n" + "\n\n".join(map(_marker, marked)),
        (unreadable, NoteFile("slide.png")),
        (captioned, None),
        (whole_meeting, NoteFile("agenda.png")),
    )

    text = exported_text(
        render(build_document(parts, ["notes"]), export_format), export_format
    )
    lines = [line for line in text.splitlines() if line.strip()]

    start = lines.index("Attached: slide.png at 01:05")
    assert lines[start : start + 4] == [
        "Attached: slide.png at 01:05",
        "The capture at 02:05 is no longer available.",
        "This capture is no longer available.",
        "Attached: agenda.png",
    ]
    assert "[[capture" not in text


def test_a_capture_stays_in_the_notes_when_my_notes_are_left_out() -> None:
    note = _note(1)
    parts = _with_captures(
        f"## Fees\n\n{_marker(note)}\n\n## User Notes\n- [User] 01:05 Budget slide",
        (note, NoteFile("slide.png", _picture())),
    )

    def pictures(parts) -> list[list[bool]]:
        """For each section, whether each picture's caption is under it."""
        return [
            [
                block.caption_below
                for block in section.blocks
                if type(block) is ImageBlock
            ]
            for section in build_document(parts, ["notes", "transcript"]).sections
        ]

    assert pictures(parts) == [[True], [False]]
    left_out = replace(parts, include_user_notes=False)
    assert pictures(left_out) == [[True], []]
    assert "User Notes" not in _txt(left_out, ["notes"])


def test_a_heading_moves_to_the_next_page_with_its_picture() -> None:
    note = _note(1)
    # The headings would fit under these, and the picture would not.
    above = ["They rose."] * 20
    parts = _with_captures(
        "\n\n".join([*above, "## Topics", "### Fees", _marker(note)]),
        (note, NoteFile("slide.png", _picture())),
    )

    payload = render(build_document(parts, ["notes"]), "pdf")
    with pdfplumber.open(BytesIO(payload)) as pdf:
        text = [page.extract_text().splitlines() for page in pdf.pages]

    page = next(page for page in text if "01:05 Budget slide" in page)
    assert "Topics" in page and "Fees" in page


def _pages(parts) -> list[tuple[str, int]]:
    """Each page's text, and how many pictures it shows."""
    payload = render(build_document(parts, ["notes"]), "pdf")
    with pdfplumber.open(BytesIO(payload)) as pdf:
        return [
            (
                page.extract_text(),
                # The letterhead's logo is the only image this narrow.
                sum(image["width"] > 100 for image in page.images),
            )
            for page in pdf.pages
        ]


def test_short_sections_with_pictures_share_pages() -> None:
    notes = [_note(number, f"Still{number}.") for number in range(1, 9)]
    parts = _with_captures(
        "\n\n".join(
            f"## Topic{number}.\n\n{_marker(note)}"
            for number, note in enumerate(notes, start=1)
        ),
        *((note, NoteFile("slide.png", _picture(480, 270))) for note in notes),
    )

    pages = _pages(parts)

    # Two fit on a page, the first one included, under the section's title.
    assert [pictures for _, pictures in pages] == [2, 2, 2, 2]
    for number in range(1, 9):
        with_heading = [text for text, _ in pages if f"Topic{number}." in text]
        assert len(with_heading) == 1 and f"Still{number}." in with_heading[0]
    for text, pictures in pages:
        assert pictures == text.count("Topic") == text.count("Still")


def test_a_caption_longer_than_its_page_leaves_no_heading_behind() -> None:
    note = _note(1, "word " * 700)
    parts = _with_captures(
        "\n\n".join([*["They rose."] * 20, "## Topics", _marker(note)]),
        (note, NoteFile("slide.png", _picture())),
    )

    assert [pictures for text, pictures in _pages(parts) if "Topics" in text] == [1]


def _word_numbers(payload: bytes) -> dict[str, int]:
    """The number Word gives each numbered paragraph, by the paragraph's text."""
    document = Document(BytesIO(payload))
    numbering = document.part.numbering_part.element
    counts: dict[int, int] = {}
    numbers = {}
    for paragraph in document.paragraphs:
        if not paragraph.style.name.startswith("List Number"):
            continue
        num_id = paragraph._p.pPr.numPr.numId.val
        if num_id not in counts:
            start = numbering.num_having_numId(num_id).find(
                f"{qn('w:lvlOverride')}/{qn('w:startOverride')}"
            )
            counts[num_id] = int(start.get(qn("w:val"))) - 1
        counts[num_id] += 1
        numbers[paragraph.text] = counts[num_id]
    return numbers


@pytest.mark.parametrize(
    ("markdown", "expected"),
    [
        ("1. ash\n\n{marker}\n\n2. bay\n3. elm", {"ash": 1, "bay": 2, "elm": 3}),
        ("1. ash\n{marker}\n2. bay", {"ash": 1, "bay": 2}),
        ("7. ash\n8. bay", {"ash": 7, "bay": 8}),
        ("1. ash\n\n   ```\n   code\n   ```\n2. bay", {"ash": 1, "bay": 2}),
        (
            "1. ash\n   1. fir\n   2. oak\n2. bay\n   1. yew",
            {"ash": 1, "fir": 1, "oak": 2, "bay": 2, "yew": 1},
        ),
    ],
    ids=["marker", "marker-close", "start", "code", "nested"],
)
def test_numbered_items_keep_their_numbers_in_every_format(markdown, expected) -> None:
    note = _note(1)
    parts = _with_captures(
        markdown.format(marker=_marker(note)), (note, NoteFile("a.png", _picture()))
    )
    files = {
        kind: render(build_document(parts, ["notes"]), kind)
        for kind in ("txt", "pdf", "docx")
    }

    assert _word_numbers(files["docx"]) == expected
    for kind in ("txt", "pdf"):
        lines = [line.strip() for line in exported_text(files[kind], kind).splitlines()]
        for text, number in expected.items():
            assert f"{number}. {text}" in lines, kind


@pytest.mark.parametrize("export_format", ["txt", "pdf", "docx"])
@pytest.mark.parametrize("before", ["a\rb\rc\rd\n", "They rose.\r\rBy 4%.\r\n\r\n"])
def test_a_lone_carriage_return_does_not_misplace_a_capture(
    export_format, before
) -> None:
    note = _note(1)
    parts = _with_captures(
        f"{before}{_marker(note)}\nThe end.", (note, NoteFile("slide.png"))
    )

    text = exported_text(
        render(build_document(parts, ["notes"]), export_format), export_format
    )

    lines = [line for line in text.splitlines() if line.strip()]
    at = lines.index("Attached: slide.png at 01:05")
    assert lines[at - 1] in ("d", "By 4%.")
    assert lines[at + 1] == "The end."
    assert "[[capture" not in text


def test_the_notes_are_parsed_once(monkeypatch) -> None:
    parsed = []
    parse = MarkdownIt.parse
    monkeypatch.setattr(
        MarkdownIt,
        "parse",
        lambda self, source, env=None: parsed.append(source) or parse(self, source),
    )
    note = _note(1)

    build_document(
        _with_captures(f"## Fees\n\n{_marker(note)}", (note, NoteFile("a.png"))),
        ["notes"],
    )

    assert len(parsed) == 1


def test_every_picture_shares_its_page_with_its_caption() -> None:
    shapes = [(1280, 720), (700, 1600), (1600, 60), (1280, 720), (400, 300)]
    notes = [_note(number, f"Still{number}") for number in range(1, len(shapes) + 1)]
    parts = _with_captures(
        "## Fees\n\n" + "\n\n".join(["They rose."] * 18 + [*map(_marker, notes)]),
        *(
            (note, NoteFile("slide.png", _picture(*shape)))
            for note, shape in zip(notes, shapes)
        ),
    )

    with pdfplumber.open(
        BytesIO(render(build_document(parts, ["notes"]), "pdf"))
    ) as pdf:
        captions: dict[str, tuple[int, float]] = {}
        pictures = []
        for page in pdf.pages:
            for word in page.extract_words():
                if word["text"].startswith("Still"):
                    captions[word["text"]] = (page.page_number, word["top"])
            # The letterhead's logo is the only image narrower than 100 points.
            pictures += [
                (page.page_number, image)
                for image in sorted(page.images, key=lambda image: image["top"])
                if image["width"] > 100
            ]
            assert all(0 < image["x0"] < image["x1"] < 595 for image in page.images)

    assert len(pictures) == len(shapes)
    for (width, height), note, (number, image) in zip(shapes, notes, pictures):
        page_number, top = captions[note.body]
        assert page_number == number
        assert 0 < top - image["bottom"] < 20
        assert image["width"] / image["height"] == pytest.approx(width / height, 0.02)
        assert image["height"] <= IMAGE_MAX_HEIGHT_PT + 0.5


@pytest.mark.parametrize("case", MARKER_CASES["lines"], ids=lambda case: case["name"])
def test_exports_read_the_marker_lines_the_notes_editor_reads(case) -> None:
    shown = Paragraph(plain("shown"))
    blocks = notes_to_blocks(
        parse_notes(case["line"]),
        {case["id"] or "7b0f2c1e-4a53-4d6f-9d0b-2f6f5f6a1c3d": shown},
    )

    assert (blocks == (shown,)) is (case["id"] is not None)


def test_the_meeting_time_is_in_the_readers_timezone() -> None:
    # 10:00 UTC on a summer date is 11:00 in London.
    text = _txt()

    assert "Date: 26 July 2026, 11:00 BST" in text
    assert format_meeting_datetime(datetime(2026, 1, 5, 9, 30), "America/New_York") == (
        "5 January 2026, 04:30 EST"
    )


def test_transcript_lines_keep_the_documented_stamp_and_speaker() -> None:
    text = _txt(sections=["transcript"])

    assert "[00:00] Peter: Let us begin.\n[01:05] Anna: Agreed." in text


# -- branding --------------------------------------------------------------------


def test_branded_exports_carry_the_letterhead_and_footer() -> None:
    assert "Generated by Nojoin" in _txt()
    pdf_text = _pdf_text()
    assert "Nojoin" in pdf_text
    assert "Generated by Nojoin" in pdf_text
    # The footer's site link is a real link annotation, not only text.
    assert _pdf_link_targets(branded=True) == {theme.SITE_URL}


def test_unbranded_exports_drop_the_letterhead_and_footer() -> None:
    # The analytics notes still name Nojoin where they explain how a figure
    # was measured; the setting removes the advertising, not the method.
    txt = _txt(branded=False)
    pdf_text = _pdf_text(branded=False)
    docx_bytes = render(
        build_document(meeting_parts(), ALL_SECTIONS, branded=False), "docx"
    )
    document = Document(BytesIO(docx_bytes))
    footers = " ".join(
        p.text
        for s in document.sections
        for f in (s.footer, s.first_page_footer)
        for p in f.paragraphs
    )

    assert "Nojoin \u00b7 Meeting record" not in txt
    assert "Generated by Nojoin" not in txt
    assert "Generated by Nojoin" not in pdf_text
    assert _pdf_link_targets(branded=False) == set()
    assert "Generated by Nojoin" not in footers
    assert document.core_properties.author == ""


def test_docx_core_properties_do_not_name_the_library() -> None:
    payload = render(build_document(meeting_parts(), ["notes"]), "docx")
    properties = Document(BytesIO(payload)).core_properties

    assert properties.title == "Architecture Review"
    assert properties.author == "Nojoin"
    assert "python-docx" not in (properties.comments or "")


def test_pdf_footer_counts_pages() -> None:
    text = _pdf_text()

    assert "Page 1 of " in text


# -- analytics -------------------------------------------------------------------


def test_analytics_sections_appear_in_the_tabs_order() -> None:
    text = _txt(sections=["analytics"])
    headings = [
        "## Who spoke",
        "## Who spoke when",
        "## How the conversation moved",
        "## Talking over each other",
        "## How people spoke",
        "## What was discussed",
    ]
    positions = [text.index(heading) for heading in headings]

    assert positions == sorted(positions)
    assert (
        "Speaking time: 16m 40s   Speakers: 2   Silence: 16.7%   Talked over: ≥3.1%"
        in text
    )


def test_analytics_figures_match_the_tab() -> None:
    text = _txt(sections=["analytics"])

    assert "| Peter   |   60% |        10m 0s | ████████████░░░░░░░░ |" in text
    assert (
        "People spoke over each other for at least 37s of this meeting (3.1%), across 2 moments."
        in text
    )
    assert "182 wpm" in text and "conversational" in text
    assert "Read by AI, not measured." in text
    assert "Who owns the migration?" in text
    assert "[Unchallenged]" in text


def test_tiers_that_were_never_measured_are_reported_not_skipped() -> None:
    analytics = analytics_payload(
        audio_overlap=None,
        audio_overlap_status="pending",
        delivery=None,
        delivery_status="pending",
        ai=None,
        ai_status="unavailable",
    )
    text = _txt(meeting_parts(analytics=analytics), ["analytics"])

    assert "Talked over: –" in text
    assert (
        "Not measured yet. Measure delivery on the Analytics tab also listens" in text
    )
    assert (
        "Not measured yet. Delivery is measured from the meeting's audio on request"
        in text
    )
    assert "This needs an AI provider, and none is configured" in text


def test_a_meeting_without_speakers_has_no_analytics_yet() -> None:
    text = _txt(meeting_parts(analytics=None), ["analytics"])

    assert "No analytics yet." in text


def test_the_attribution_warning_uses_the_tabs_wording() -> None:
    analytics = analytics_payload(
        attribution_warning={
            "reasons": [
                {"code": "speaker_cap_bound", "max_speakers": 6},
                {"code": "unnamed_speakers", "speaker_keys": ["k2"]},
                {"code": "a_future_code"},
            ]
        }
    )
    text = _txt(meeting_parts(analytics=analytics), ["analytics"])

    assert "These figures depend on who Nojoin thinks was speaking" in text
    assert (
        "This meeting has as many speakers as its limit of 6. If more people "
        "spoke, their speech is counted under the ones shown."
    ) in text
    assert "Not everyone has been named yet: Anna." in text


def test_a_retired_reason_code_prints_no_warning() -> None:
    # `high_overlap` was removed in #481. An export never prints a reason it
    # has no wording for, nor a warning heading over an empty list.
    analytics = analytics_payload(
        attribution_warning={
            "reasons": [{"code": "high_overlap", "overlap_share": 0.2}]
        }
    )
    text = _txt(meeting_parts(analytics=analytics), ["analytics"])

    assert "These figures depend on who Nojoin thinks was speaking" not in text
    assert "talked over each other for" not in text


def test_charts_render_in_pdf_and_docx() -> None:
    pdf_text = _pdf_text(sections=["analytics"])
    payload = render(build_document(meeting_parts(), ["analytics"]), "docx")
    with ZipFile(BytesIO(payload)) as archive:
        images = [name for name in archive.namelist() if name.startswith("word/media/")]

    # The talk-share chart labels each bar directly.
    assert "Peter" in pdf_text and "60%" in pdf_text
    # Three charts plus the logo in the two headers.
    assert len(images) >= 4


def test_a_pdf_chart_takes_its_heading_and_introduction_to_its_page() -> None:
    story = _StoryBuilder(_Styles(theme.BRAND)).flowables(
        overlap_blocks(analytics_payload())
    )

    # The heading, the hint, the summary and the chart move as one, so the
    # heading never ends a page with its chart on the next.
    kept = story[0]
    assert isinstance(kept, KeepTogether)
    contents = kept._content
    assert contents[0].getPlainText() == "Talking over each other"
    assert "People spoke over each other" in contents[2].getPlainText()
    assert any(isinstance(flowable, ChartFlowable) for flowable in contents)
    # The closing notes are not held to the chart's page.
    assert all(not isinstance(flowable, KeepTogether) for flowable in story[1:])


def test_a_docx_chart_keeps_its_heading_and_introduction_with_it() -> None:
    payload = render(build_document(meeting_parts(), ["analytics"]), "docx")
    paragraphs = Document(BytesIO(payload)).paragraphs
    start = next(
        index
        for index, paragraph in enumerate(paragraphs)
        if paragraph.text == "Talking over each other"
    )
    chart = next(
        index
        for index in range(start, len(paragraphs))
        if paragraphs[index]._p.xpath(".//pic:pic")
    )

    assert chart - start == 3
    assert all(
        paragraph.paragraph_format.keep_with_next
        for paragraph in paragraphs[start:chart]
    )
    assert not paragraphs[chart + 1].paragraph_format.keep_with_next


def test_the_overlap_and_ai_explanations_say_each_thing_once() -> None:
    text = _txt(sections=["analytics"])

    assert text.count("writes speech down one line at a time") == 1
    assert "Read from the transcript by AI" not in text
    assert "Taken from the transcript, with quotes you can check." in text


# -- characters Word cannot hold -------------------------------------------------------


def test_docx_text_drops_only_what_xml_cannot_hold() -> None:
    kept = "tab\tnewline\nreturn\r \u00e9 \x7f\x85 \ufffd \U0001d11e"

    assert xml_safe(kept) == kept
    assert xml_safe("a\x00\x01\x08\x0b\x0c\x1f\ud800\udfff\ufffe\uffffb") == "ab"


def test_a_png_chart_label_survives_a_paragraph_separator() -> None:
    label = TextShape(0, 12, "Pe\rter\x85Anna\u2029Jon", 8.5, theme.FOREGROUND)

    assert paint_png(Scene(80, 20, (label,), "")).startswith(b"\x89PNG")


def test_a_docx_export_drops_control_characters_from_every_section() -> None:
    # Issue #685: one of these anywhere in a meeting failed the export with a 500.
    bad = "\x01\x08\ufffe"
    analytics = analytics_payload()
    # The carriage return reaches a chart label, which Pillow lays out.
    analytics["speakers"][0]["name"] = f"Pe{bad}\rter"
    analytics["ai"]["topics"][0]["title"] = f"Database{bad} choice"
    parts = meeting_parts(
        title=f"Architecture{bad} Review",
        speaker_names=(f"Pe{bad}ter", "Anna"),
        speaker_names_by_label={"SPEAKER_00": f"Pe{bad}ter", "SPEAKER_01": "Anna"},
        notes=f"## Key{bad} Decisions\n\n| ID | Decision |\n| --- | --- |\n"
        f"| DEC{bad}-001 | Use{bad} Postgres |\n",
        segments=(
            {"speaker": "SPEAKER_00", "start": 0.0, "end": 4.0, "text": f"Let{bad} us"},
        ),
        timeline_notes=(
            TimelineNote(
                recording_id=7, kind="point", body=f"Check{bad} it", anchor_ms=1_000
            ),
        ),
        analytics=analytics,
    )

    document = Document(BytesIO(render(build_document(parts, ALL_SECTIONS), "docx")))

    body = "\n".join(paragraph.text for paragraph in document.paragraphs)
    cells = {cell.text for table in document.tables for cell in table._cells}
    assert document.core_properties.title == "Architecture Review"
    assert "Architecture Review" in document.sections[0].header.paragraphs[0].text
    assert "Speakers  Peter, Anna" in body
    assert "Key Decisions" in body
    assert {"DEC-001", "Use Postgres"} <= cells
    assert "Database choice" in body
    assert "[00:00]\tPeter: Let us" in body
    assert "[00:01] Note: Check it" in body


# -- parity with the Analytics tab ---------------------------------------------------


def test_number_formats_match_format_duration_ts() -> None:
    assert format_duration(0) == "0s"
    assert format_duration(59_400) == "59s"
    assert format_duration(59_500) == "1m 0s"
    assert format_duration(3_725_000) == "1h 2m"
    assert format_timestamp(65_999) == "1:05"
    assert format_timestamp(3_725_000) == "1:02:05"
    assert format_share(0.4213) == "42.1%"
    assert format_share(0.5) == "50%"
    assert format_share(0.00049) == "0%"
    assert format_latency(640) == "0.6s"
    assert format_latency(12_000) == "12s"


def test_pace_bands_match_delivery_insights_ts() -> None:
    assert [pace_band(value) for value in (None, 0, 119, 120, 159, 199, 239, 240)] == [
        None,
        None,
        "deliberate",
        "measured",
        "measured",
        "conversational",
        "brisk",
        "fast",
    ]


def test_delivery_comparisons_match_delivery_insights_ts() -> None:
    delivery = analytics_payload()["delivery"]
    readings = build_delivery_readings(
        delivery,
        {"k1": 600_000, "k2": 400_000},
        {
            "k1": {
                "meetings": 5,
                "words_per_minute": 150,
                "pitch_spread_semitones": 4.0,
                "pauses_per_minute": 2.0,
            }
        },
    )

    assert readings["k1"].pause_rate == 2.0
    assert readings["k1"].baseline == "faster than their usual across 5 meetings"
    assert readings["k2"].pitch_movement == "more varied than others here"
    assert readings["k1"].pitch_movement == "flatter than others here"
    assert readings["k2"].baseline is None


def test_too_little_speech_gets_no_comparison() -> None:
    delivery = {
        "speakers": {
            "k1": {
                "words_per_minute": 150,
                "pitch_spread_semitones": 9.0,
                "pause_count": 1,
                "analysed_utterances": 4,
            }
        }
    }
    reading = build_delivery_readings(delivery, {"k1": 60_000})["k1"]

    assert reading.pace == "measured"
    assert reading.pitch_movement is None
    assert reading.pauses is None


# -- speaker colours ---------------------------------------------------------------------


def test_client_colours_keep_only_palette_keys() -> None:
    raw = '{"SPEAKER_00": "Blue", "SPEAKER_01": "#ff0000", "SPEAKER_02": "javascript", "x": 3}'

    assert parse_client_colors(raw) == {"SPEAKER_00": SPEAKER_PALETTE["blue"]}
    assert parse_client_colors("not json") == {}
    assert parse_client_colors('["blue"]') == {}


def test_colours_fall_back_to_saved_then_slots_without_repeating() -> None:
    labels = [f"SPEAKER_{index:02d}" for index in range(11)]
    colors = resolve_label_colors(
        labels, {"SPEAKER_03": "teal"}, {"SPEAKER_00": SPEAKER_PALETTE["red"]}
    )

    assert colors["SPEAKER_00"] == SPEAKER_PALETTE["red"]
    assert colors["SPEAKER_03"] == SPEAKER_PALETTE["teal"]
    assert [colors[f"SPEAKER_{index:02d}"] for index in (1, 2, 4)] == list(
        CHART_SLOTS[:3]
    )
    # Past the eighth fallback slot, speakers share the neutral colour.
    assert colors["SPEAKER_10"] == CHART_OTHER


def test_analytics_speakers_take_their_transcript_colour() -> None:
    speakers = analytics_payload()["speakers"] + [
        {
            "speaker_key": "unattributed",
            "name": "Unattributed",
            "diarization_label": None,
            "color": None,
        }
    ]
    colors = analytics_speaker_colors(
        speakers, {"SPEAKER_00": "#111111", "SPEAKER_01": "#222222"}
    )

    assert colors == {"k1": "#111111", "k2": "#222222", "unattributed": CHART_OTHER}


def test_speaker_names_are_darkened_until_readable() -> None:
    yellow = SPEAKER_PALETTE["yellow"]

    assert contrast_on_white(yellow) < 4.5
    assert contrast_on_white(readable_on_white(yellow)) >= 4.5
    assert readable_on_white("#171717") == "#171717"


# -- plain-text notes ----------------------------------------------------------------------


def test_realigned_tables_stay_valid_markdown_and_keep_alignment() -> None:
    source = "Intro\n\n| a | Long header |\n| --: | --- |\n| 1 | x |\n\nOutro"

    # A right-aligned column right-justifies its header cell too.
    assert realign_markdown_tables(source) == (
        "Intro\n\n|   a | Long header |\n| --: | ----------- |\n|   1 | x           |\n\nOutro"
    )


# -- embedded fonts --------------------------------------------------------------------------


def test_obfuscation_is_its_own_inverse_and_touches_only_the_header() -> None:
    font = bytes(range(256)) * 4
    key = uuid.UUID("01234567-89ab-cdef-0123-456789abcdef")

    hidden = obfuscate(font, key)

    assert hidden[32:] == font[32:]
    assert hidden[:32] != font[:32]
    assert obfuscate(hidden, key) == font


def test_docx_embeds_geist_regular_and_bold() -> None:
    payload = render(build_document(meeting_parts(), ["notes"]), "docx")
    with ZipFile(BytesIO(payload)) as archive:
        content_types = archive.read("[Content_Types].xml").decode()
        font_parts = [
            name for name in archive.namelist() if name.startswith("word/fonts/")
        ]
        font_table = archive.read("word/fontTable.xml").decode()
        settings = archive.read("word/settings.xml").decode()

    assert OBFUSCATED_FONT_CONTENT_TYPE in content_types
    assert len(font_parts) == 2
    assert 'w:name="Geist"' in font_table
    assert "w:embedRegular" in font_table and "w:embedBold" in font_table
    assert "w:embedTrueTypeFonts" in settings
