"""What a poll tells an open page about lines it does not bring.

A page follows a meeting by cursor and reads the whole transcript every 15
minutes at most. Two changes reach lines it holds without an event it can see:
a merge, which relabels who talks over a line, and a database restore, after
which new events can pass the cursor and even take its number.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text, update
from sqlmodel import Session

from backend.api.v1.endpoints.transcripts import utterance_reads
from backend.models.recording import Recording
from backend.models.speaker import RecordingSpeaker
from backend.tests.test_people_rename_merge_postgres import Database, Speaker, _meeting
from backend.tests.test_people_rename_merge_postgres import client as client
from backend.tests.test_people_rename_merge_postgres import db as db

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("stub_celery_dispatch")]

SPEAKERS = [Speaker("SPEAKER_00"), Speaker("SPEAKER_01"), Speaker("SPEAKER_02")]
# SPEAKER_02's own line is not spoken while line-a is.
LINES = [
    {"id": "line-a", "start": 0.0, "end": 4.0, "speaker": "SPEAKER_00"}
    | {"text": "We agreed the budget.", "overlapping_speakers": ["SPEAKER_02"]},
    {"id": "line-b", "start": 5.0, "end": 7.0, "speaker": "SPEAKER_01"}
    | {"text": "The launch is in spring."},
    {"id": "line-c", "start": 8.0, "end": 9.0, "speaker": "SPEAKER_02"}
    | {"text": "I will send the figures."},
]


@pytest.fixture
def meeting(db: Database) -> str:
    recording_id = _meeting(db, SPEAKERS, segments=[dict(line) for line in LINES])
    with Session(db.engine) as session:
        return session.get_one(Recording, recording_id).public_id


async def _poll(client: AsyncClient, meeting: str, cursor: int | None = None) -> Any:
    response = await client.get(
        f"/api/v1/transcripts/{meeting}/utterances",
        params={} if cursor is None else {"after_revision": cursor},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _overlaps(reply: Any) -> dict[str, list[str]]:
    return {line["id"]: line["overlapping_speakers"] for line in reply["utterances"]}


async def _merge(client: AsyncClient, meeting: str) -> None:
    response = await client.post(
        f"/api/v1/speakers/recordings/{meeting}/merge",
        json={
            "source_speaker_label": "SPEAKER_02",
            "target_speaker_label": "SPEAKER_01",
        },
    )
    assert response.status_code == 200, response.text


async def test_a_poll_names_the_merges_that_relabel_lines_it_does_not_bring(
    client: AsyncClient, meeting: str
) -> None:
    held = await _poll(client, meeting)
    assert "merged_speakers" not in held
    assert _overlaps(held)["line-a"] == ["SPEAKER_02"]

    await _merge(client, meeting)

    delta = await _poll(client, meeting, held["revision"])
    assert set(_overlaps(delta)) == {"line-c"}
    assert delta["merged_speakers"] == {"SPEAKER_02": "SPEAKER_01"}
    assert _overlaps(await _poll(client, meeting))["line-a"] == ["SPEAKER_01"]


async def test_a_merge_undone_while_the_lines_are_read_is_still_seen_as_undone(
    db: Database, client: AsyncClient, meeting: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The next poll shows the page that a merge its lines were read under is gone."""
    await _merge(client, meeting)
    read_lines = utterance_reads.serialize_canonical_delta

    def undone_after(*args: Any, **kwargs: Any) -> Any:
        lines = read_lines(*args, **kwargs)
        with Session(db.engine) as session:
            session.execute(update(RecordingSpeaker).values(merged_into_id=None))
            session.commit()
        return lines

    monkeypatch.setattr(utterance_reads, "serialize_canonical_delta", undone_after)
    whole = await _poll(client, meeting)

    assert _overlaps(whole)["line-a"] == ["SPEAKER_01"]
    assert whole["merged_speakers"] == {"SPEAKER_02": "SPEAKER_01"}
    monkeypatch.undo()
    assert "merged_speakers" not in await _poll(client, meeting, whole["revision"])


async def _correct(client: AsyncClient, meeting: str, words: str) -> None:
    response = await client.patch(
        f"/api/v1/transcripts/{meeting}/utterances/line-b/text", json={"text": words}
    )
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("number_is", ["taken again", "skipped"])
async def test_a_poll_shows_that_a_restore_took_the_cursors_event(
    db: Database, client: AsyncClient, meeting: str, number_is: str
) -> None:
    backed_up = await _poll(client, meeting)
    await _correct(client, meeting, "lost with the restore")
    held = await _poll(client, meeting, backed_up["revision"])
    assert held["after_revision_at"] == backed_up["revision_at"]
    assert held["revision"] > backed_up["revision"]

    # As a restore leaves it: the events since are gone, and so is their count.
    with db.engine.begin() as connection:
        connection.execute(
            text("DELETE FROM transcript_utterance_events WHERE id > :newest"),
            {"newest": backed_up["revision"]},
        )
        connection.execute(
            text(
                "SELECT setval(pg_get_serial_sequence("
                "'transcript_utterance_events', 'id'), :newest)"
            ),
            {
                "newest": backed_up["revision"]
                if number_is == "taken again"
                else held["revision"]
            },
        )
    now = await _poll(client, meeting)
    while now["revision"] <= held["revision"]:
        await _correct(client, meeting, f"said after event {now['revision']}")
        now = await _poll(client, meeting, held["revision"])

    if number_is == "taken again":
        assert now["after_revision_at"] != held["revision_at"]
    else:
        assert "after_revision_at" not in now
    # From here on, the cursor is good again.
    later = await _poll(client, meeting, now["revision"])
    assert later["after_revision_at"] == now["revision_at"]


async def test_a_cursor_whose_number_went_to_another_recording_has_no_time(
    db: Database, client: AsyncClient, meeting: str
) -> None:
    """As after a restore, when the next event written was another meeting's."""
    with Session(db.engine) as session:
        other = session.get_one(Recording, _meeting(db, SPEAKERS)).public_id
    number = (await _poll(client, other))["revision"]

    assert "after_revision_at" in await _poll(client, other, number)
    assert "after_revision_at" not in await _poll(client, meeting, number)
