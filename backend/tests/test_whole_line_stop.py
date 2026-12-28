"""Edits around the Stop of a capture that writes whole lines.

A Stop can fail and leave the capture to be resumed, and once it succeeds the
lines it leaves wait for the final words. An edit made then, or while the live
text and its speakers are written, must keep its place and its effect.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import update
from sqlmodel import Session, select

from backend.api.v1.endpoints.speakers import routes_global, routes_recording
from backend.api.v1.endpoints.speakers.helpers import MergeRequest, MergeRequestLabels
from backend.api.v1.endpoints.transcripts import (
    edits,
    routes_segments,
    routes_utterances,
)
from backend.api.v1.endpoints.transcripts.helpers import (
    FindReplaceRequest,
    TranscriptSegmentSpeakerUpdate,
    TranscriptSegmentsUpdate,
    TranscriptSegmentTextUpdate,
    TranscriptUtteranceSpeakerPatch,
    TranscriptUtteranceTextPatch,
)
from backend.models.pipeline import TranscriptUtterance
from backend.models.recording import SPEAKER_INFERENCE_STEP, Recording, RecordingStatus
from backend.models.speaker import GlobalSpeaker
from backend.models.transcript import Transcript
from backend.tests.test_canonical_publication_fence import Database
from backend.tests.test_canonical_publication_fence import (
    publication_database as publication_database,
)
from backend.tests.test_speaker_edit_races import (
    ALICE,
    CAROL,
    SPEAKER,
    Edit,
    Library,
    _add_lines,
    _run,
)
from backend.tests.test_whole_line_speaker_changes import (
    BLAIRS,
    CAPTURES,
    _assert_the_copy_holds_the_rows,
    _capture,
    _publish_the_final_words,
    _stop,
    _who,
)
from backend.utils.canonical_pipeline import serialize_canonical_utterances
from backend.utils.canonical_pipeline.live_labels import (
    LiveLabelDecision,
    apply_live_speaker_labels,
)
from backend.utils.transcript_settling import update_capture_settling_state

SPOKEN = ["old one", "old two", "old 3", "blair's"]


@pytest.fixture(autouse=True)
def no_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    async def dispatch(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(routes_segments, "dispatch_task", dispatch)
    for routes in (routes_segments, routes_utterances):
        monkeypatch.setattr(routes, "_dispatch_meeting_edge_refresh", dispatch)


def _lines(library: Library) -> list[dict[str, Any]]:
    with Session(library.engine) as session:
        return serialize_canonical_utterances(session, library.meetings[0].id)


def _words(library: Library) -> list[str]:
    return [line["text"] for line in _lines(library)]


def _transcript(session: Session, library: Library) -> Transcript:
    return session.exec(
        select(Transcript).where(Transcript.recording_id == library.meetings[0].id)
    ).one()


def _replace(library: Library, find: str, replace: str) -> Edit:
    return lambda db, user: routes_segments.find_and_replace(
        library.meetings[0].public_id,
        FindReplaceRequest(find_text=find, replace_text=replace),
        db,
        user,
    )


def _write_all(library: Library, lines: list[dict[str, Any]]) -> Edit:
    return lambda db, user: routes_segments.update_transcript_segments(
        library.meetings[0].public_id,
        TranscriptSegmentsUpdate(segments=lines),
        db,
        user,
    )


@pytest.mark.parametrize("edited", [False, True], ids=["left alone", "edited"])
@pytest.mark.parametrize("capture", list(CAPTURES))
def test_a_line_heard_after_a_failed_stop_stays_before_what_is_said_next(
    publication_database: Database, capture: str, edited: bool
) -> None:
    library = _capture(publication_database, CAPTURES[capture])
    recording_id = library.meetings[0].id

    def turn(phase: str, *lines: tuple[float, float, str]) -> None:
        with Session(library.engine) as session:
            update_capture_settling_state(
                _transcript(session, library),
                capture_epoch=1,
                sealed=phase == "sealed",
                phase=phase,
            )
            session.flush()
            _add_lines(session, recording_id, *lines)
            session.commit()

    turn("sealed", (20, 25, "a late line"))
    if edited:
        lines = _lines(library)
        lines[1]["text"] = "corrected"
        asyncio.run(_run(library, _write_all(library, lines)))
    turn("live", (30, 35, "after the resume"))
    turn("live", (25, 30, "heard at the second try"))

    said = [SPOKEN[0], "corrected" if edited else SPOKEN[1], *SPOKEN[2:]]
    assert _words(library) == [
        *said,
        "a late line",
        "heard at the second try",
        "after the resume",
    ]


def _by_place(library: Library, kind: str) -> Edit:
    """An edit of the whole transcript, or of a place in it, as API clients send."""
    public_id = library.meetings[0].public_id
    if kind == "replace all":
        return _replace(library, "old", "new")
    if kind.startswith("every line"):
        lines = [
            {**line, "text": line["text"].replace("old", "new")}
            for line in _lines(library)
        ]
        if kind == "every line":
            for line in lines:
                line.pop("id")
        return _write_all(library, lines)
    if kind == "a line's words":
        return lambda db, user: routes_segments.update_transcript_segment_text(
            public_id, 0, TranscriptSegmentTextUpdate(text="new one"), db, user
        )
    return lambda db, user: routes_segments.update_segment_speaker(
        public_id, 0, TranscriptSegmentSpeakerUpdate(new_speaker_name=CAROL), db, user
    )


REPLACED = ["new one", "new two", "new 3", "blair's"]
AFTER = {
    "replace all": (REPLACED, ALICE),
    "every line": (REPLACED, ALICE),
    "every line by its id": (REPLACED, ALICE),
    "a line's words": (["new one", *SPOKEN[1:]], ALICE),
    "a line's speaker": (SPOKEN, CAROL),
}


@pytest.mark.parametrize("kind", list(AFTER))
@pytest.mark.parametrize("capture", list(CAPTURES))
def test_an_edit_made_before_the_final_words_outlives_them(
    publication_database: Database, capture: str, kind: str
) -> None:
    """It changed the stored copy alone, which the final words replace."""
    library = _capture(publication_database, CAPTURES[capture])
    _stop(library)

    result = asyncio.run(_run(library, _by_place(library, kind)))

    assert not isinstance(result, HTTPException), result.detail
    words, speaker = AFTER[kind]
    assert _words(library) == words
    _assert_the_copy_holds_the_rows(library)

    _publish_the_final_words(library, words=SPOKEN)

    assert _who(library)[0] == (words[0], speaker)
    assert _words(library) == words


WORD_BY_WORD = {"eligible": True, "phase": "live", "policy": {"enabled": True}}
FINAL = [{"start": 0.0, "end": 20.0, "text": "old final", "speaker": SPEAKER}]


def _store_the_final_words(library: Library) -> None:
    """As the first pass does before it names the speakers and writes the lines."""
    with Session(library.engine) as session:
        recording = session.get_one(Recording, library.meetings[0].id)
        recording.status = RecordingStatus.PROCESSING
        transcript = _transcript(session, library)
        transcript.segments, transcript.text = FINAL, "old final"
        transcript.complete_transcription()
        session.commit()


def _assert_an_edit_waits_for_the_final_words(library: Library, edit: Edit) -> None:
    refused = asyncio.run(_run(library, edit))

    assert isinstance(refused, HTTPException)
    assert (refused.status_code, refused.detail) == (
        409,
        edits.FINAL_WORDS_ON_THEIR_WAY,
    )
    with Session(library.engine) as session:
        assert _transcript(session, library).segments == FINAL


@pytest.mark.parametrize("kind", list(AFTER))
@pytest.mark.parametrize(
    ("state", "heard"),
    [
        (CAPTURES["settling off"], SPOKEN),
        (CAPTURES["settling off"], []),
        (WORD_BY_WORD, []),
    ],
    ids=["live lines", "no live lines", "word by word, no live lines"],
)
def test_an_edit_waits_for_final_words_that_are_not_lines_yet(
    publication_database: Database, state: dict[str, Any], heard: list[str], kind: str
) -> None:
    """The first pass stores its words, names the speakers, then writes the lines.
    Until it does, the copy and the lines differ, and it replaces the copy."""
    library = _capture(publication_database, state)
    _stop(library)
    edit = _by_place(library, kind)
    if not heard:
        with Session(library.engine) as session:
            session.execute(update(TranscriptUtterance).values(state="superseded"))
            session.commit()
    _store_the_final_words(library)

    _assert_an_edit_waits_for_the_final_words(library, edit)
    assert _words(library) == heard


def test_merging_people_leaves_the_final_words_that_are_not_lines_yet(
    publication_database: Database,
) -> None:
    """Into someone new to the meeting, it put the live words back in the copy, and
    an edit of them was then taken, for the final words to replace."""
    library = _capture(publication_database, CAPTURES["settling off"])
    with Session(library.engine) as session:
        carol = GlobalSpeaker(name=CAROL, user_id=library.owner)
        session.add(carol)
        session.commit()
        people = MergeRequest(
            source_speaker_id=library.blair, target_speaker_id=int(carol.id or 0)
        )
    _stop(library)
    _store_the_final_words(library)

    merged = asyncio.run(
        _run(library, lambda db, user: routes_global.merge_speakers(people, db, user))
    )

    assert not isinstance(merged, HTTPException), merged.detail
    _assert_an_edit_waits_for_the_final_words(library, _replace(library, "old", "new"))

    _publish_the_final_words(library)

    assert _who(library)[-1] == ("blair's", CAROL)


def test_a_bulk_save_cannot_take_out_a_line_before_the_final_words(
    publication_database: Database,
) -> None:
    """They keep a line changed by hand, and would bring this one back. Once they
    are lines it can, as while the meeting's speakers are inferred."""
    library = _capture(publication_database, CAPTURES["settling off"])
    _stop(library)

    lines = [{**line, "id": None} for line in _lines(library)[1:]]

    refused = asyncio.run(_run(library, _write_all(library, lines)))

    assert isinstance(refused, HTTPException)
    assert refused.detail == edits.FINAL_WORDS_ON_THEIR_WAY
    assert _words(library) == SPOKEN

    _publish_the_final_words(library)
    with Session(library.engine) as session:
        _transcript(session, library).complete_transcription()
        recording = session.get_one(Recording, library.meetings[0].id)
        recording.status = RecordingStatus.PROCESSING
        recording.processing_step = SPEAKER_INFERENCE_STEP
        session.commit()

    saved = asyncio.run(_run(library, _write_all(library, lines)))

    assert not isinstance(saved, HTTPException), saved.detail
    assert _words(library) == SPOKEN[1:]


@pytest.mark.parametrize("capture", list(CAPTURES))
def test_edits_hold_while_live_text_and_speakers_are_written(
    publication_database: Database, capture: str
) -> None:
    """Corrections and speaker changes race the live steps, then the capture stops."""
    library = _capture(publication_database, CAPTURES[capture])
    meeting = library.meetings[0]
    ids = [str(line["id"]) for line in _lines(library)]
    heard: list[str] = []
    editing = True

    def step() -> None:
        """One live step adds a line, and another names the speakers it hears."""
        start = 20 + 5 * len(heard)
        words = f"live {len(heard)}"
        with Session(library.engine) as session:
            _add_lines(session, meeting.id, (start, start + 5, words))
            session.commit()
        heard.append(words)
        with Session(library.engine) as session:
            apply_live_speaker_labels(
                session,
                recording_id=meeting.id,
                settled_ms=0,
                decide=lambda start_ms, _end: LiveLabelDecision(
                    BLAIRS if start_ms == 15_000 else SPEAKER, locked=False, share=1.0
                ),
            )
            session.commit()

    async def capture_on() -> None:
        while editing or len(heard) < 8:
            await asyncio.to_thread(step)

    async def edit() -> None:
        nonlocal editing
        changes: list[Edit] = [
            lambda db, user: routes_utterances.update_transcript_utterance_text(
                meeting.public_id,
                ids[0],
                TranscriptUtteranceTextPatch(text="corrected"),
                db=db,
                current_user=user,
            ),
            lambda db, user: routes_utterances.update_transcript_utterance_speaker(
                meeting.public_id,
                ids[1],
                TranscriptUtteranceSpeakerPatch(
                    new_speaker_name=CAROL, scope="utterance_only"
                ),
                db=db,
                current_user=user,
            ),
            _replace(library, "old 3", "new 3"),
            lambda db, user: routes_recording.merge_recording_speakers(
                meeting.public_id,
                MergeRequestLabels(
                    source_speaker_label=BLAIRS, target_speaker_label=SPEAKER
                ),
                db,
                user,
            ),
        ]
        try:
            for tab, change in enumerate([*changes, *changes[:3]]):
                before = len(heard)
                result = await _run(library, change, f"tab-{tab}")
                assert not isinstance(result, HTTPException), result.detail
                while len(heard) == before:
                    await asyncio.sleep(0.01)
        finally:
            editing = False

    async def race() -> None:
        work: list[Coroutine[Any, Any, None]] = [capture_on(), edit()]
        await asyncio.wait_for(asyncio.gather(*work), 60)

    asyncio.run(race())
    asked = [("corrected", ALICE), ("old two", CAROL), ("new 3", ALICE)]
    expected = [*asked, ("blair's", ALICE), *((words, ALICE) for words in heard)]

    assert _who(library) == expected

    _stop(library)

    assert _who(library) == expected
    _assert_the_copy_holds_the_rows(library)
