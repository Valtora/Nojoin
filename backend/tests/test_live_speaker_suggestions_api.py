"""Live chip polling, acceptance and dismissal through the owned recording API."""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from backend.models.transcript import Transcript
from backend.tests.live_naming_fixtures import ONE, TWO
from backend.tests.sqlite_schemas import (
    DOCUMENTS_SCHEMA,
    RECORDING_AUDIO_CHUNK_CURSORS_SCHEMA,
    RECORDING_TAGS_SCHEMA,
    TAGS_SCHEMA,
    USERS_SCHEMA,
)
from backend.tests.test_live_speaker_naming_api import (
    REC,
    _count,
    _events,
    _name,
    _seed,
)
from backend.tests.test_live_speaker_naming_api import (
    client as client,
)
from backend.tests.test_live_speaker_naming_api import (
    session_maker as session_maker,
)
from backend.utils.speaker_name_suggestions import load_transcript_speaker_suggestions
from backend.utils.speaker_names.live_suggestions import (
    refresh_live_speaker_suggestions,
)

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
async def users_table(session_maker: Any) -> None:
    """The read looks up whether the owner wants live suggestions; with no
    row, the default (on) holds."""
    async with session_maker() as db:
        await db.execute(text(USERS_SCHEMA))
        await db.commit()


async def _refresh(session_maker: Any) -> None:
    async with session_maker() as db:
        await db.run_sync(lambda session: refresh_live_speaker_suggestions(session, 1))


async def _seed_proposals(session_maker: Any, **kwargs: Any) -> None:
    await _seed(session_maker, **kwargs)
    async with session_maker() as db:
        await db.execute(
            text(
                "UPDATE transcript_utterances SET text = "
                "CASE speaker_label WHEN :one THEN :alex WHEN :two THEN :blair ELSE text END"
            ),
            {"one": ONE, "two": TWO, "alex": "I'm Alex.", "blair": "My name is Blair."},
        )
        await db.commit()
    await _refresh(session_maker)


async def _review(session_maker: Any) -> list[dict[str, Any]]:
    async with session_maker() as db:
        return load_transcript_speaker_suggestions(await db.get(Transcript, 1))


async def _dismiss(client: AsyncClient, label: str = ONE) -> Any:
    return await client.post(
        f"/api/v1/speakers/recordings/{REC}/live/{label}/suggestions/reject"
    )


async def test_polling_carries_whole_proposal_map_even_without_new_utterances(
    client: AsyncClient, session_maker: Any
) -> None:
    await _seed_proposals(session_maker)

    full = (await client.get(f"/api/v1/transcripts/{REC}/utterances")).json()
    delta = await client.get(
        f"/api/v1/transcripts/{REC}/utterances",
        params={"after_revision": full["revision"]},
    )

    assert full["live_speaker_suggestions"] == {ONE: "Alex", TWO: "Blair"}
    assert delta.status_code == 200, delta.text
    assert delta.json()["utterances"] == []
    assert delta.json()["live_speaker_suggestions"] == full["live_speaker_suggestions"]
    assert delta.json()["live_speaker_names"] == {}
    assert await _events(session_maker) == []


@pytest.mark.parametrize(
    ("name", "status"), [("Alex", "accepted"), ("Alexis", "superseded")]
)
async def test_acceptance_or_manual_rename_is_the_users_authoritative_event(
    client: AsyncClient, session_maker: Any, name: str, status: str
) -> None:
    await _seed_proposals(session_maker)

    response = await _name(client, ONE, name)
    await _refresh(session_maker)
    read = (await client.get(f"/api/v1/transcripts/{REC}/utterances")).json()

    assert response.status_code == 200, response.text
    assert read["live_speaker_names"] == {ONE: name}
    assert read["live_speaker_suggestions"] == {TWO: "Blair"}
    (event,) = await _events(session_maker)
    assert (event["name"], event["source"], event["authority"], event["surface"]) == (
        name,
        "user",
        40,
        "live",
    )
    assert event["created_by_user_id"] == 1
    assert (event["anchor_start_ms"], event["anchor_end_ms"]) == (0, 6000)
    review = {item["diarization_label"]: item for item in await _review(session_maker)}
    assert review[ONE]["status"] == status
    assert review[ONE]["resolution_actor_user_id"] == 1
    assert await _count(session_maker, "global_speakers") == 0
    assert await _count(session_maker, "recording_speakers") == 0


async def test_dismissal_survives_more_evidence_and_a_different_candidate(
    client: AsyncClient, session_maker: Any
) -> None:
    await _seed_proposals(session_maker)
    before = await _review(session_maker)

    response = await _dismiss(client)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "live_speaker_names": {},
        "live_speaker_suggestions": {TWO: "Blair"},
    }
    await _refresh(session_maker)
    async with session_maker() as db:
        await db.execute(
            text(
                "UPDATE transcript_utterances SET text = :words WHERE speaker_label = :label"
            ),
            {"words": "My name is Casey.", "label": ONE},
        )
        await db.commit()
    await _refresh(session_maker)

    read = (await client.get(f"/api/v1/transcripts/{REC}/utterances")).json()
    assert read["live_speaker_suggestions"] == {TWO: "Blair"}
    after = await _review(session_maker)
    assert [item["id"] for item in after] == [item["id"] for item in before]
    rejected = next(item for item in after if item["diarization_label"] == ONE)
    assert rejected["status"] == "rejected"
    assert rejected["resolution_actor_user_id"] == 1
    assert await _events(session_maker) == []
    assert await _count(session_maker, "global_speakers") == 0


@pytest.mark.parametrize("label", ["LIVE_PROVISIONAL_9", "SPEAKER_00", "UNKNOWN"])
async def test_a_label_without_a_current_proposal_cannot_be_dismissed(
    client: AsyncClient, session_maker: Any, label: str
) -> None:
    await _seed_proposals(session_maker)
    before = await _review(session_maker)

    response = await _dismiss(client, label)

    assert response.status_code == 404, response.text
    assert await _review(session_maker) == before
    assert await _events(session_maker) == []


async def test_another_owners_live_proposal_cannot_be_dismissed(
    client: AsyncClient, session_maker: Any
) -> None:
    await _seed_proposals(session_maker, owner=2)
    before = await _review(session_maker)

    response = await _dismiss(client)

    assert response.status_code == 404, response.text
    assert await _review(session_maker) == before


@pytest.mark.parametrize("status", ["QUEUED", "PROCESSING", "PROCESSED", "ERROR"])
async def test_stopping_capture_closes_dismissal_and_hides_the_pending_map(
    client: AsyncClient, session_maker: Any, status: str
) -> None:
    await _seed_proposals(session_maker)
    before = await _review(session_maker)
    async with session_maker() as db:
        await db.execute(
            text("UPDATE recordings SET status = :status"), {"status": status}
        )
        await db.commit()

    response = await _dismiss(client)
    read = (await client.get(f"/api/v1/transcripts/{REC}/utterances")).json()

    assert response.status_code == 409, response.text
    assert read["live_speaker_suggestions"] == {}
    assert await _review(session_maker) == before
    assert await _events(session_maker) == []


async def test_after_stop_the_transcript_read_drops_pending_live_proposals(
    client: AsyncClient, session_maker: Any
) -> None:
    await _seed_proposals(session_maker)
    assert (await _dismiss(client)).status_code == 200
    async with session_maker() as db:
        # The further tables the recording detail read joins.
        for schema in (
            DOCUMENTS_SCHEMA,
            TAGS_SCHEMA,
            RECORDING_TAGS_SCHEMA,
            RECORDING_AUDIO_CHUNK_CURSORS_SCHEMA,
        ):
            await db.execute(text(schema))
        await db.execute(text("UPDATE recordings SET status = 'PROCESSED'"))
        await db.commit()

    response = await client.get(f"/api/v1/recordings/{REC}")

    assert response.status_code == 200, response.text
    assert [
        (item["diarization_label"], item["status"])
        for item in response.json()["transcript"]["speaker_name_suggestions"]
    ] == [(ONE, "rejected")]


async def test_a_merged_speakers_introduction_names_the_speaker_it_joined(
    client: AsyncClient, session_maker: Any
) -> None:
    await _seed(session_maker)
    async with session_maker() as db:
        await db.execute(
            text(
                "UPDATE transcript_utterances SET text = "
                "CASE speaker_label WHEN :one THEN :alex ELSE :other END"
            ),
            {"one": ONE, "alex": "I'm Alex.", "other": "Thanks, carry on."},
        )
        await db.commit()
    await _refresh(session_maker)
    merged = await client.post(
        f"/api/v1/speakers/recordings/{REC}/live/{ONE}/merge",
        json={"into_label": TWO},
    )
    assert merged.status_code == 200, merged.text

    await _refresh(session_maker)
    read = (await client.get(f"/api/v1/transcripts/{REC}/utterances")).json()
    # The group's proposal sits on the label it joined, which its lines show.
    assert read["live_speaker_suggestions"] == {TWO: "Alex"}

    # Naming a merged label names its group and answers the group's proposal.
    response = await _name(client, ONE, "Alex")
    assert response.status_code == 200, response.text
    await _refresh(session_maker)
    read = (await client.get(f"/api/v1/transcripts/{REC}/utterances")).json()
    assert read["live_speaker_suggestions"] == {}
    review = {
        item["diarization_label"]: item["status"]
        for item in await _review(session_maker)
        if item.get("origin") == "live_self_introduction"
    }
    # The merge moved the proposal onto the label joined; it is the one answered.
    assert review == {TWO: "accepted"}


# A dismissal holds for the rest of the recording, so a merge into a dismissed
# label drops the name pending on the merged one (the maintainer's call on #981).
@pytest.mark.parametrize("joined", ["has_its_own", "has_none", "was_dismissed"])
async def test_a_paused_merge_moves_a_pending_proposal_to_the_label_joined(
    client: AsyncClient, session_maker: Any, joined: str
) -> None:
    await _seed_proposals(session_maker)
    if joined == "was_dismissed":
        assert (await _dismiss(client, TWO)).status_code == 200
    if joined == "has_none":
        async with session_maker() as db:
            await db.execute(
                text(
                    "UPDATE transcript_utterances SET text = '' WHERE speaker_label = :two"
                ),
                {"two": TWO},
            )
            await db.commit()
        await _refresh(session_maker)
    async with session_maker() as db:
        await db.execute(text("UPDATE recordings SET status = 'PAUSED'"))
        await db.commit()

    merged = await client.post(
        f"/api/v1/speakers/recordings/{REC}/live/{ONE}/merge",
        json={"into_label": TWO},
    )
    assert merged.status_code == 200, merged.text

    # No naming check runs while paused: the read alone shows the move.
    read = (await client.get(f"/api/v1/transcripts/{REC}/utterances")).json()
    assert (
        read["live_speaker_suggestions"]
        == {
            "has_its_own": {TWO: "Blair"},
            "has_none": {TWO: "Alex"},
            "was_dismissed": {},
        }[joined]
    )


async def test_a_dismissed_label_stays_without_a_name_after_a_merge_into_it(
    client: AsyncClient, session_maker: Any
) -> None:
    await _seed_proposals(session_maker)
    assert (await _dismiss(client, TWO)).status_code == 200

    merged = await client.post(
        f"/api/v1/speakers/recordings/{REC}/live/{ONE}/merge",
        json={"into_label": TWO},
    )
    assert merged.status_code == 200, merged.text
    # The group still holds "I'm Alex.", now read as the dismissed label's.
    await _refresh(session_maker)
    await _refresh(session_maker)

    read = (await client.get(f"/api/v1/transcripts/{REC}/utterances")).json()
    assert read["live_speaker_suggestions"] == {}
    review = {
        item["diarization_label"]: (item["status"], item["resolution_reason"])
        for item in await _review(session_maker)
    }
    assert review == {
        ONE: ("superseded", "live_speaker_merged_into_dismissed"),
        TWO: ("rejected", "user_rejected"),
    }
