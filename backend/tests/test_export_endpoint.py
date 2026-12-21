"""GET /transcripts/{id}/export: choosing sections, legacy requests, branding.

The canonical-table reads are replaced with fixed results; what is under test
is how the route turns a request into a document, not the derivations behind
it, which have their own tests.
"""

from __future__ import annotations

import asyncio
import json
import zlib
from datetime import datetime
from io import BytesIO
from types import SimpleNamespace

import pytest
from docx import Document as WordDocument
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlmodel import select

from backend.api.deps import get_current_user, get_db
from backend.api.v1.endpoints.transcripts import routes_analytics, routes_export
from backend.api.v1.endpoints.transcripts.router import router
from backend.models.document import Document, DocumentStatus
from backend.models.recording import Recording
from backend.models.speaker import RecordingSpeaker
from backend.models.timeline_note import TimelineNote
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.tests.export_fixtures import (
    NOTES_WITH_TABLES,
    NOTES_WITH_USER_NOTES,
    analytics_payload,
    exported_text,
)
from backend.tests.sqlite_schemas import (
    DOCUMENTS_SCHEMA,
    GLOBAL_SPEAKERS_SCHEMA,
    RECORDING_SPEAKER_DRIFT_REFUSALS_SCHEMA,
    RECORDING_SPEAKERS_SCHEMA,
    RECORDINGS_SCHEMA,
    SPEAKER_NAME_EVENTS_SCHEMA,
    TIMELINE_NOTES_SCHEMA,
    TRANSCRIPTS_SCHEMA,
    USERS_SCHEMA,
)
from backend.utils.capture_markers import capture_marker
from backend.utils.config_defaults import EXPORT_BRANDING_KEY
from backend.utils.config_manager import config_manager

SEGMENTS = [
    {"speaker": "SPEAKER_00", "start": 0.0, "end": 4.0, "text": "Let us begin."},
    {"speaker": "SPEAKER_01", "start": 5.0, "end": 8.0, "text": "Agreed."},
]


@pytest.fixture
def api(monkeypatch):
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    app = FastAPI()
    app.include_router(router, prefix="/transcripts")

    async def override_db():
        async with maker() as session:
            yield session

    state = SimpleNamespace(user=None, analytics_reads=0, recording=None, maker=maker)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: state.user

    monkeypatch.setattr(
        routes_export,
        "build_transcript_segments_for_read",
        lambda _session, _recording_id: SEGMENTS,
    )

    def compute(_session, _recording):
        state.analytics_reads += 1
        payload = analytics_payload()
        return (
            5,
            {
                key: payload[key]
                for key in ("speakers", "metrics", "attribution_warning")
            },
            {},
        )

    monkeypatch.setattr(routes_analytics, "_backfill_and_compute", compute)
    monkeypatch.setattr(
        config_manager, "get", lambda key, default=None: state.config.get(key, default)
    )
    state.config = {}

    async def setup(*, notes: str | None = NOTES_WITH_TABLES):
        # Once per test: a second export in the same test reuses the meeting.
        if state.recording is not None:
            return state.recording
        async with engine.begin() as conn:
            for schema in (
                USERS_SCHEMA,
                RECORDINGS_SCHEMA,
                TRANSCRIPTS_SCHEMA,
                GLOBAL_SPEAKERS_SCHEMA,
                RECORDING_SPEAKERS_SCHEMA,
                RECORDING_SPEAKER_DRIFT_REFUSALS_SCHEMA,
                TIMELINE_NOTES_SCHEMA,
                DOCUMENTS_SCHEMA,
                SPEAKER_NAME_EVENTS_SCHEMA,
            ):
                await conn.execute(text(schema))
        state.user = User(
            id=1,
            username="alice",
            hashed_password="x",
            role="user",
            settings={"timezone": "Europe/London"},
        )
        async with maker() as session:
            session.add(state.user)
            recording = Recording(
                id=7,
                name="Architecture Review",
                audio_path="/tmp/review.wav",
                status="PROCESSED",
                user_id=1,
                duration_seconds=1800,
                upload_progress=100,
                processing_progress=100,
            )
            session.add(recording)
            for index, name in enumerate(("Peter", "Anna")):
                session.add(
                    RecordingSpeaker(
                        recording_id=7,
                        diarization_label=f"SPEAKER_{index:02d}",
                        local_name=name,
                    )
                )
            session.add(
                Transcript(
                    recording_id=7,
                    transcript_status="completed",
                    notes_status="completed",
                    notes=notes,
                    analytics_status="pending",
                    analytics_payload={},
                )
            )
            session.add(
                TimelineNote(
                    recording_id=7,
                    created_by_user_id=1,
                    kind="point",
                    body="Check the budget",
                    anchor_ms=6_000,
                )
            )
            await session.commit()
            await session.refresh(recording)
            state.recording = recording
            return recording

    async def export(recording, **params):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://t"
        ) as client:
            return await client.get(
                f"/transcripts/{recording.public_id}/export", params=params
            )

    yield SimpleNamespace(setup=setup, export=export, state=state)
    app.dependency_overrides.clear()


def _run(api, notes: str | None = NOTES_WITH_TABLES, **params):
    async def go():
        recording = await api.setup(notes=notes)
        return await api.export(recording, **params)

    return asyncio.run(go())


def test_any_combination_of_sections_comes_back_in_the_fixed_order(api) -> None:
    response = _run(api, sections=["transcript", "notes"], export_format="txt")

    assert response.status_code == 200, response.text
    body = response.text
    assert body.index("MEETING NOTES") < body.index("TRANSCRIPT")
    assert "[00:00] Peter: Let us begin." in body
    assert 'NotesAndTranscript.txt"' in response.headers["content-disposition"]


def test_a_file_is_named_for_its_sections_and_dated_in_the_readers_zone() -> None:
    # 20:30 UTC on 31 October is already 1 November in Tokyo.
    recording = Recording(
        name="Weekly Sync",
        audio_path="/tmp/weekly-sync.wav",
        created_at=datetime(2026, 10, 31, 20, 30),
    )

    def name(sections: tuple[str, ...], zone: str = "UTC") -> str:
        return routes_export._filename(recording, sections, "pdf", zone)

    assert name(("notes",)) == "20261031_Weekly Sync_Notes.pdf"
    assert name(("analytics", "transcript")) == (
        "20261031_Weekly Sync_AnalyticsAndTranscript.pdf"
    )
    assert name(("notes", "analytics", "transcript")) == (
        "20261031_Weekly Sync_FullExport.pdf"
    )
    assert name(("transcript",), "Asia/Tokyo") == "20261101_Weekly Sync_Transcript.pdf"


def test_the_legacy_content_type_still_works(api) -> None:
    response = _run(api, content_type="both", export_format="txt")

    assert response.status_code == 200
    assert "MEETING NOTES" in response.text and "TRANSCRIPT" in response.text
    assert "ANALYTICS" not in response.text


def test_sections_win_over_content_type(api) -> None:
    response = _run(
        api, content_type="transcript", sections=["notes"], export_format="txt"
    )

    assert "MEETING NOTES" in response.text
    assert "TRANSCRIPT" not in response.text
    assert '_Notes.txt"' in response.headers["content-disposition"]


def test_a_notes_only_export_without_notes_is_refused(api) -> None:
    response = _run(api, notes=None, sections=["notes"])

    assert response.status_code == 404
    assert response.json()["detail"] == "No meeting notes available to export"


def test_analytics_are_read_only_when_asked_for(api) -> None:
    _run(api, sections=["notes"])
    assert api.state.analytics_reads == 0

    response = _run(api, sections=["analytics"], export_format="txt")
    assert api.state.analytics_reads == 1
    assert "## Who spoke" in response.text
    # Delivery was never measured; the export says so instead of measuring it.
    assert "Not measured yet." in response.text


def test_every_format_renders(api) -> None:
    for export_format, media_type, magic in (
        ("pdf", "application/pdf", b"%PDF"),
        (
            "docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            b"PK",
        ),
        ("txt", "text/plain; charset=utf-8", b"Nojoin"),
    ):
        response = _run(
            api,
            sections=["notes", "analytics", "transcript"],
            export_format=export_format,
        )
        assert response.status_code == 200, (export_format, response.text)
        assert response.headers["content-type"] == media_type
        assert response.content.startswith(magic)


def test_the_branding_setting_turns_the_letterhead_off(api) -> None:
    api.state.config = {EXPORT_BRANDING_KEY: False}
    response = _run(api, sections=["notes"], export_format="txt")

    assert "Generated by Nojoin" not in response.text
    assert "Nojoin \u00b7 Meeting record" not in response.text


def test_speaker_colours_from_the_dialog_are_accepted(api) -> None:
    colors = json.dumps({"SPEAKER_00": "violet", "SPEAKER_01": "not-a-colour"})
    response = _run(
        api, sections=["transcript"], export_format="docx", speaker_colors=colors
    )

    assert response.status_code == 200


def test_an_unknown_section_is_rejected(api) -> None:
    response = _run(api, sections=["audio"])

    assert response.status_code == 422


def test_the_transcript_carries_the_readers_notes_unless_left_out(api) -> None:
    with_notes = _run(api, sections=["transcript"], export_format="txt")
    without = _run(
        api, sections=["transcript"], export_format="txt", include_notes="false"
    )

    assert with_notes.status_code == 200, with_notes.text
    assert (
        "[00:05] Anna: Agreed.\n\n> [00:06] Note: Check the budget" in with_notes.text
    )
    assert without.status_code == 200, without.text
    assert "Check the budget" not in without.text
    assert "[00:00] Peter: Let us begin.\n[00:05] Anna: Agreed." in without.text


@pytest.mark.parametrize("export_format", ["txt", "pdf", "docx"])
def test_leaving_the_readers_notes_out_drops_them_from_the_notes_too(
    api, export_format: str
) -> None:
    def export(**params) -> str:
        response = _run(
            api,
            notes=NOTES_WITH_USER_NOTES,
            sections=["notes"],
            export_format=export_format,
            **params,
        )
        assert response.status_code == 200, response.text
        return exported_text(response.content, export_format)

    kept = export()
    left_out = export(include_notes="false")

    assert "User Notes" in kept and "Ask about catering" in kept, kept
    assert "Peter books the venue." in left_out, left_out
    assert "User Notes" not in left_out, left_out
    assert "Ask about catering" not in left_out, left_out


def test_a_notes_file_follows_its_note_unless_my_notes_are_left_out(
    api, tmp_path
) -> None:
    frame = tmp_path / "frame.png"
    Image.new("RGB", (320, 180), (240, 240, 240)).save(frame, format="PNG")

    async def go():
        recording = await api.setup()
        async with api.state.maker() as session:
            note = (await session.execute(select(TimelineNote))).scalar_one()
            session.add(
                Document(
                    recording_id=recording.id,
                    note_id=note.id,
                    title="capture.png",
                    file_path=str(frame),
                    file_type="image/png",
                    status=DocumentStatus.PENDING,
                )
            )
            await session.commit()
        kept = await api.export(recording, sections=["transcript"], export_format="txt")
        left_out = await api.export(
            recording,
            sections=["transcript"],
            export_format="txt",
            include_notes="false",
        )
        docx = await api.export(
            recording, sections=["transcript"], export_format="docx"
        )
        return kept, left_out, docx

    kept, left_out, docx = asyncio.run(go())

    assert kept.status_code == 200, kept.text
    assert "> [00:06] Note: Check the budget\n> Attached: capture.png" in kept.text
    assert "capture.png" not in left_out.text
    assert docx.status_code == 200, docx.text
    word = WordDocument(BytesIO(docx.content))
    assert len(word.inline_shapes) == 1
    assert "[00:06] Note: Check the budget" in exported_text(docx.content, "docx")


def test_captures_in_the_notes_come_from_this_meeting_and_never_fail_the_file(
    api, tmp_path
) -> None:
    """One good image, one damaged, one missing, and one of another meeting."""
    ids = {
        key: f"00000000-0000-4000-8000-{number:012d}"
        for number, key in enumerate(("good", "damaged", "missing", "other"), start=1)
    }
    Image.new("RGB", (320, 180), (240, 240, 240)).save(tmp_path / "good.png")
    Image.new("RGB", (320, 180), (10, 10, 10)).save(tmp_path / "other.png")
    # A header chunk cut short, on which Pillow raises a bare ValueError.
    header = b"IHDR" + bytes(5)
    (tmp_path / "damaged.png").write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + (5).to_bytes(4, "big")
        + header
        + zlib.crc32(header).to_bytes(4, "big")
    )
    notes = "## Fees\n\nThey rose.\n\n" + "\n\n".join(map(capture_marker, ids.values()))

    async def go():
        recording = await api.setup(notes=notes)
        async with api.state.maker() as session:
            session.add(User(id=2, username="bob", hashed_password="x", role="user"))
            session.add(
                Recording(id=8, name="Other", audio_path="/tmp/o.wav", user_id=2)
            )
            for number, (key, public_id) in enumerate(ids.items(), start=101):
                session.add(
                    TimelineNote(
                        id=number,
                        public_id=public_id,
                        recording_id=8 if key == "other" else 7,
                        created_by_user_id=1,
                        kind="point",
                        body=f"The {key} slide",
                        anchor_ms=number * 1_000,
                    )
                )
                session.add(
                    Document(
                        recording_id=8 if key == "other" else 7,
                        note_id=number,
                        title=f"{key}.png",
                        file_path=str(tmp_path / f"{key}.png"),
                        file_type="image/png",
                        status=DocumentStatus.PENDING,
                    )
                )
            await session.commit()
        files = {
            (export_format, include_notes): await api.export(
                recording,
                sections=["notes"],
                export_format=export_format,
                include_notes=include_notes,
            )
            for export_format in ("txt", "pdf", "docx")
            for include_notes in ("true", "false")
        }
        return files, await api.export(
            recording, sections=["notes", "transcript"], export_format="docx"
        )

    files, both = asyncio.run(go())

    for (export_format, _), response in files.items():
        assert response.status_code == 200, response.text
        text = exported_text(response.content, export_format)
        assert "Attached: damaged.png at 01:42" in text, text
        assert "Attached: missing.png at 01:43" in text, text
        assert "This capture is no longer available." in text, text
        assert "other" not in text and "[[capture" not in text, text
        if export_format == "txt":
            assert "Attached: good.png at 01:41" in text, text
        else:
            assert "01:41 The good slide" in " ".join(text.split()), text
        if export_format == "docx":
            assert len(WordDocument(BytesIO(response.content)).inline_shapes) == 1
    # Once where the notes place it, and once under its note in the transcript.
    assert len(WordDocument(BytesIO(both.content)).inline_shapes) == 2


def test_a_text_export_names_images_without_drawing_them(
    api, tmp_path, monkeypatch
) -> None:
    public_id = "00000000-0000-4000-8000-000000000001"
    Image.new("RGB", (320, 180), (240, 240, 240)).save(tmp_path / "slide.png")
    drawn = []
    draw = routes_export.render_for_export
    monkeypatch.setattr(
        routes_export,
        "render_for_export",
        lambda path: drawn.append(path) or draw(path),
    )

    async def go():
        recording = await api.setup(notes=f"## Fees\n\n{capture_marker(public_id)}")
        async with api.state.maker() as session:
            session.add(
                TimelineNote(
                    id=101,
                    public_id=public_id,
                    recording_id=7,
                    created_by_user_id=1,
                    kind="point",
                    body="Budget slide",
                    anchor_ms=6_000,
                )
            )
            session.add(
                Document(
                    recording_id=7,
                    note_id=101,
                    title="slide.png",
                    file_path=str(tmp_path / "slide.png"),
                    file_type="image/png",
                    status=DocumentStatus.PENDING,
                )
            )
            await session.commit()
        sections = ["notes", "transcript"]
        text = await api.export(recording, sections=sections, export_format="txt")
        drawn_for_text = len(drawn)
        await api.export(recording, sections=sections, export_format="pdf")
        return text, drawn_for_text

    text, drawn_for_text = asyncio.run(go())

    assert "Attached: slide.png at 00:06" in text.text
    assert "Budget slide\n> Attached: slide.png" in text.text
    assert (drawn_for_text, len(drawn)) == (0, 1)
