"""An edit costs what it changes, not how long the meeting is.

Changing one line of a four-hour meeting used to read the transcript row four
times, answer with every line, and, during a capture, leave a copy of them all
that each live transcription step then read ten times. A page can now ask for
the changes alone, and they must bring it to what a full read would show.
"""

import re
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import text
from sqlmodel import Session, select

from backend.models.pipeline import ProcessingRunKind
from backend.models.transcript import Transcript
from backend.tests.sqlite_schemas import P_TAGS_SCHEMA, PEOPLE_TAGS_SCHEMA
from backend.tests.test_detail_read_line_loads import _watch
from backend.tests.test_line_split_api import SETTLING_STATE, _line
from backend.tests.test_live_settling_publication import _request, _words
from backend.tests.test_live_settling_publication import _seed as _seed_capture
from backend.tests.test_live_settling_publication import (
    settling_engine as settling_engine,
)
from backend.tests.test_live_speaker_naming_api import REC, _seed
from backend.tests.test_live_speaker_naming_api import client as client
from backend.tests.test_live_speaker_naming_api import session_maker as session_maker
from backend.utils.canonical_pipeline import (
    append_utterances_from_segments,
    refresh_transcript_projection_from_canonical,
    update_utterance_text,
)
from backend.utils.canonical_pipeline.live_compatibility import drop_stored_lines
from backend.utils.canonical_pipeline.live_settling import publish_live_settling
from backend.utils.config_manager import config_manager

LINES = 6
URL = f"/api/v1/transcripts/{REC}"


KINDS: dict[str, tuple[str, dict[str, Any] | None]] = {
    # The recording's status, and what its capture says of its lines.
    "finished": ("PROCESSED", None),
    "live": ("UPLOADING", SETTLING_STATE),
    "paused": ("PAUSED", {**SETTLING_STATE, "phase": "paused"}),
    # Before its first step says how the words are transcribed from now on.
    "resumed": ("UPLOADING", {**SETTLING_STATE, "policy": {"enabled": None}}),
    # Transcribed a whole line at a time, by a CPU worker or with settling off.
    "whole lines": (
        "UPLOADING",
        {**SETTLING_STATE, "policy": {"enabled": False}, "settled": False},
    ),
    "settling off": ("UPLOADING", {"phase": "live"}),
}


async def _meeting(session_maker: Any, kind: str) -> dict[str, str]:
    """Six lines of two words; returns the word each can be split before."""
    status, state = KINDS[kind]
    live = state is not None
    settles = live and state.get("settled") is True
    await _seed(session_maker, status=status, lines=[])
    segments = [
        {**_line(index, locked=True, marked=settles), "speaker": "SPEAKER_00"}
        for index in range(LINES)
    ]
    async with session_maker() as session:
        for schema in (PEOPLE_TAGS_SCHEMA, P_TAGS_SCHEMA):
            await session.execute(text(schema))
        transcript = await session.get(Transcript, 1)
        transcript.settling_state = dict(state) if state else None
        await session.commit()

        def write(sync: Session) -> None:
            append_utterances_from_segments(
                sync,
                recording_id=1,
                segments=segments,
                source="live",
                run_kind=ProcessingRunKind.LIVE,
            )
            if live:
                drop_stored_lines(sync, sync.get(Transcript, 1))
            else:
                refresh_transcript_projection_from_canonical(sync, 1)

        await session.run_sync(write)
        await session.commit()
    return {
        segment["id"]: segment["confidence_payload"]["asr_segments"][0]["words"][1][
            "id"
        ]
        for segment in segments
    }


async def _read(client: Any) -> dict[str, Any]:
    response = await client.get(f"{URL}/utterances")
    assert response.status_code == 200, response.text
    return response.json()


async def _counter(session_maker: Any) -> int:
    async with session_maker() as session:
        return (
            await session.execute(text("SELECT change_sequence FROM transcripts"))
        ).scalar_one()


def _apply(held: dict[str, Any], reply: dict[str, Any]) -> list[dict[str, Any]]:
    """The lines a page shows once it adds an edit's reply to those it holds."""
    lines = {line["id"]: line for line in held["utterances"]}
    lines.update({line["id"]: line for line in reply["utterances"]})
    for removed in reply["tombstones"]:
        lines.pop(removed, None)
    return sorted(lines.values(), key=lambda line: line["start"])


async def _text(client: Any, _words: Any, query: dict[str, Any]) -> Any:
    return await client.patch(
        f"{URL}/utterances/line-2/text", json={"text": "Changed"}, params=query
    )


async def _undo(client: Any, _words: Any, query: dict[str, Any]) -> Any:
    """Undo and redo write a line's earlier or later text again."""
    return await client.patch(
        f"{URL}/utterances/line-2/text", json={"text": "First words."}, params=query
    )


async def _speaker(client: Any, _words: Any, query: dict[str, Any]) -> Any:
    return await client.patch(
        f"{URL}/utterances/line-2/speaker",
        json={"new_speaker_name": "Alice Example", "scope": "utterance_only"},
        params=query,
    )


async def _split(client: Any, words: dict[str, str], query: dict[str, Any]) -> Any:
    return await client.post(
        f"{URL}/utterances/line-2/split",
        json={"before_word_id": words["line-2"], "expected_revision": 1},
        params=query,
    )


async def _unlock(client: Any, _words: Any, query: dict[str, Any]) -> Any:
    return await client.request(
        "DELETE", f"{URL}/utterances/line-2/locks", params=query
    )


async def _replace(client: Any, _words: Any, query: dict[str, Any]) -> Any:
    return await client.post(
        f"{URL}/replace",
        json={"find_text": "First", "replace_text": "Second"},
        params=query,
    )


Edit = Callable[[Any, dict[str, str], dict[str, Any]], Awaitable[Any]]
EDITS = [_text, _undo, _speaker, _split, _unlock, _replace]


async def _ready_for(client: Any, session_maker: Any, edit: Edit, kind: str) -> Any:
    """The meeting, its line already corrected for an edit that takes that back."""
    words = await _meeting(session_maker, kind)
    if edit in (_undo, _unlock):
        assert (await _text(client, None, {})).status_code == 200
    return words


@pytest.mark.anyio
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("edit", EDITS, ids=lambda edit: edit.__name__.strip("_"))
async def test_an_edits_changes_bring_a_page_to_what_a_full_read_shows(
    client: Any, session_maker: Any, edit: Edit, kind: str
) -> None:
    words = await _ready_for(client, session_maker, edit, kind)
    held, counter = await _read(client), await _counter(session_maker)

    response = await edit(
        client, words, {"changes_only": True, "after_revision": held["revision"]}
    )

    assert response.status_code == 200, response.text
    reply = response.json()
    now = await _read(client)
    assert _apply(held, reply) == now["utterances"] != held["utterances"]
    assert reply["revision"] == now["revision"]
    assert reply["speakers"] == now["speakers"]
    assert len(reply["utterances"]) == {_replace: LINES, _split: 2}.get(edit, 1)
    assert reply["previous_change_sequence"] == counter
    assert reply["change_sequence"] == await _counter(session_maker) > counter


@pytest.mark.anyio
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("edit", EDITS, ids=lambda edit: edit.__name__.strip("_"))
async def test_an_edit_reads_the_stored_lines_once_and_stores_them_once(
    client: Any, session_maker: Any, edit: Edit, kind: str
) -> None:
    """During a capture, paused or not, it stores none: Stop stores them."""
    words = await _ready_for(client, session_maker, edit, kind)

    with _watch() as sent:
        response = await edit(client, words, {"changes_only": True})

    assert response.status_code == 200, response.text
    reads = [s for s in sent.statements if "transcripts.segments" in s]
    writes = [
        s for s in sent.statements if re.match(r"UPDATE transcripts SET .*segments=", s)
    ]
    assert len(reads) == 1
    if kind == "finished":
        assert len(writes) == 1
    async with session_maker() as session:
        stored = (await session.get(Transcript, 1)).segments
    assert bool(stored) is (kind == "finished")


@pytest.mark.anyio
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("edit", EDITS, ids=lambda edit: edit.__name__.strip("_"))
async def test_an_edit_answers_with_the_whole_transcript_unless_asked_otherwise(
    client: Any, session_maker: Any, edit: Edit, kind: str
) -> None:
    words = await _ready_for(client, session_maker, edit, kind)

    response = await edit(client, words, {})

    assert response.status_code == 200, response.text
    reply, now = response.json(), (await _read(client))["utterances"]
    assert "utterances" not in reply
    assert [(line["id"], line["text"]) for line in reply["segments"]] == [
        (line["id"], line["text"]) for line in now
    ]
    assert reply["text"] == " ".join(line["text"] for line in now)


@pytest.mark.anyio
async def test_a_reply_brings_what_changed_elsewhere_and_its_counter_says_so(
    client: Any, session_maker: Any
) -> None:
    await _meeting(session_maker, "finished")
    held, counter = await _read(client), await _counter(session_maker)
    elsewhere = await client.patch(
        f"{URL}/utterances/line-4/text", json={"text": "From another tab"}
    )
    assert elsewhere.status_code == 200, elsewhere.text

    query = {"changes_only": True, "after_revision": held["revision"]}
    reply = (await _text(client, None, query)).json()

    assert [line["text"] for line in reply["utterances"]] == [
        "Changed",
        "From another tab",
    ]
    assert reply["previous_change_sequence"] != counter


async def _text_by_index(client: Any, _words: Any, query: dict[str, Any]) -> Any:
    return await client.put(
        f"{URL}/segments/2/text", json={"text": "Changed"}, params=query
    )


@pytest.mark.anyio
@pytest.mark.parametrize("edit", [_text, _text_by_index, _replace])
async def test_an_edit_keeps_every_line_when_their_stored_copy_is_empty(
    client: Any, session_maker: Any, edit: Edit
) -> None:
    await _meeting(session_maker, "finished")
    async with session_maker() as session:
        await session.execute(text("UPDATE transcripts SET segments='[]', text=''"))
        await session.commit()

    response = await edit(client, {}, {})

    assert response.status_code == 200, response.text
    now = (await _read(client))["utterances"]
    assert len(now) == LINES
    async with session_maker() as session:
        stored = (await session.get(Transcript, 1)).segments
    assert [line["text"] for line in stored] == [line["text"] for line in now]


@pytest.mark.anyio
async def test_replace_all_does_not_look_its_speaker_up_for_every_line(
    client: Any, session_maker: Any
) -> None:
    await _meeting(session_maker, "finished")
    with _watch() as sent:
        response = await _replace(client, None, {"changes_only": True})

    assert response.status_code == 200, response.text
    lookups = [s for s in sent.statements if "FROM recording_speaker_aliases" in s]
    assert len(lookups) < LINES


def test_a_live_step_drops_a_copy_of_the_lines_left_by_a_pause_or_an_older_release(
    settling_engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config_manager, "get", lambda key, default=None: default)
    recording_id = _seed_capture(settling_engine)
    with Session(settling_engine) as session:

        def step(number: int) -> None:
            words = _words(("Hello", " world"))
            request = _request(session, recording_id, number)
            assert publish_live_settling(session, request=request, words=words).accepted
            session.commit()

        step(0)
        assert refresh_transcript_projection_from_canonical(session, recording_id)
        session.commit()
        step(1)
        assert session.exec(select(Transcript)).one().segments == []
        line = refresh_transcript_projection_from_canonical(session, recording_id)[0]
        update_utterance_text(
            session,
            recording_id=recording_id,
            utterance_public_id=line["id"],
            text="Hello there",
        )
        session.commit()
        step(2)
        transcript = session.exec(select(Transcript)).one()
        assert (transcript.segments, transcript.text) == ([], "")
