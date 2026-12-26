"""What the API answers about a shared meeting and the people in it.

- A person's usual speaking figures come from the reader's own meetings, so
  only a meeting's owner is given them: on the Analytics tab, in an export and
  through the connector.
- A tag filter matches the caller's own tags, in the recordings list and the
  context search.
- No answer says where the server keeps a file, or carries a person's
  voiceprint.
"""

from __future__ import annotations

import pytest
from sqlmodel import select

from backend.models.document import Document, DocumentStatus
from backend.models.people_tag import PeopleTag
from backend.models.recording_share import RecordingShare
from backend.models.speaker import (
    GlobalSpeaker,
    GlobalSpeakerRead,
    RecordingSpeaker,
)
from backend.models.tag import RecordingTag, Tag
from backend.models.transcript import Transcript
from backend.processing.delivery_descriptors import DELIVERY_METHOD_VERSION
from backend.processing.embedding_version import EMBEDDING_METHOD_VERSION
from backend.services.context_search import searchable_recording_ids
from backend.tests.sso_sharing_support import build_harness

USUAL = "faster than their usual across 3 meetings"


@pytest.fixture
async def harness():
    async for built in build_harness():
        yield built


@pytest.fixture
async def people(harness):
    return {name: await harness.add_user(name) for name in ("owner", "edit", "view")}


async def _share(session, recording, people) -> None:
    for level in ("edit", "view"):
        session.add(
            RecordingShare(
                recording_id=recording.id, user_id=people[level].id, level=level
            )
        )
    await session.commit()


async def _measured_meeting(session, recording, person_id: int, wpm: int) -> None:
    """Alice's speech in ``recording``, with its delivery measured."""
    speaker = RecordingSpeaker(
        recording_id=recording.id,
        diarization_label="SPEAKER_00",
        global_speaker_id=person_id,
    )
    session.add(speaker)
    await session.flush()
    transcript = (
        await session.execute(
            select(Transcript).where(Transcript.recording_id == recording.id)
        )
    ).scalar_one()
    transcript.segments = [
        {"start": 0.0, "end": 30.0, "speaker": "SPEAKER_00", "text": "Good morning."}
    ]
    transcript.transcript_status = "completed"
    transcript.analytics_status = "completed"
    transcript.analytics_payload = {
        "method_version": DELIVERY_METHOD_VERSION,
        "delivery": {
            "cross_speaker_loudness_comparable": True,
            "speakers": {
                f"rs:{speaker.id}": {
                    "words_per_minute": wpm,
                    "median_f0_hz": 180,
                    "pitch_spread_semitones": 4.0,
                    "pause_count": 6,
                    "speech_ms": 30_000,
                    "analysed_utterances": 20,
                }
            },
        },
    }


@pytest.fixture
async def shared_among_others(harness, people):
    """A shared meeting where Alice speaks fast, and three of the owner's own."""
    recordings = [
        await harness.add_recording(people["owner"], name=f"Planning {number}")
        for number in range(4)
    ]
    async with harness.session_maker() as session:
        person = GlobalSpeaker(name="Alice Example", user_id=people["owner"].id)
        session.add(person)
        await session.flush()
        for recording, wpm in zip(recordings, (220, 150, 150, 150)):
            await _measured_meeting(session, recording, person.id, wpm)
        await _share(session, recordings[0], people)
    return recordings[0]


@pytest.mark.anyio
@pytest.mark.parametrize("caller", ["owner", "edit", "view"])
async def test_only_the_owner_is_given_a_persons_usual_figures(
    harness, people, shared_among_others, monkeypatch, caller
) -> None:
    import backend.core.db as core_db
    from backend.core.security import MCP_READ_SCOPE
    from backend.mcp_server.auth import current_mcp_scopes, current_mcp_user
    from backend.mcp_server.tools_analytics import get_meeting_analytics

    base = f"/api/v1/transcripts/{shared_among_others.public_id}"
    async with harness.client(people[caller]) as client:
        analytics = await client.get(f"{base}/analytics")
        exported = await client.get(
            f"{base}/export", params={"sections": "analytics", "export_format": "txt"}
        )
    assert analytics.status_code == 200, analytics.text
    assert exported.status_code == 200, exported.text

    monkeypatch.setattr(core_db, "async_session_maker", harness.session_maker)
    current_mcp_user.set(people[caller])
    current_mcp_scopes.set(frozenset({MCP_READ_SCOPE}))
    tool = await get_meeting_analytics(shared_among_others.public_id)

    # Everyone reads how Alice spoke here.
    assert "220 wpm" in exported.text
    is_owner = caller == "owner"
    assert bool(analytics.json()["delivery_baselines"]) is is_owner
    assert (USUAL in exported.text) is is_owner
    assert bool(tool["delivery"]["baselines"]) is is_owner


@pytest.mark.anyio
async def test_a_tag_filter_matches_only_the_callers_own_tags(harness, people) -> None:
    owner, viewer = people["owner"], people["view"]
    recording = await harness.add_recording(owner)
    async with harness.session_maker() as session:
        await _share(session, recording, people)
        tags = {
            user.id: Tag(name="follow-up", user_id=user.id) for user in (owner, viewer)
        }
        session.add_all(tags.values())
        await session.flush()
        for tag in tags.values():
            session.add(RecordingTag(recording_id=recording.id, tag_id=tag.id))
        await session.commit()

    for caller, other in ((owner, viewer), (viewer, owner)):
        for tag_owner, expected in ((caller, 1), (other, 0)):
            tag_id = tags[tag_owner.id].id
            async with harness.client(caller) as client:
                listed = await client.get(
                    "/api/v1/recordings/", params={"tag_ids": [tag_id]}
                )
            assert listed.status_code == 200, listed.text
            assert len(listed.json()) == expected
            async with harness.session_maker() as session:
                searched = await session.execute(
                    searchable_recording_ids(caller, tag_ids=[tag_id])
                )
            assert len(searched.all()) == expected


@pytest.mark.anyio
async def test_no_answer_says_where_a_file_is_stored(harness, people) -> None:
    recording = await harness.add_recording(people["owner"], name="stored")
    async with harness.session_maker() as session:
        await _share(session, recording, people)
        session.add(
            Document(
                recording_id=recording.id,
                title="Agenda.txt",
                file_path="/srv/nojoin-test/documents/agenda.txt",
                file_type="text/plain",
                status=DocumentStatus.READY,
            )
        )
        await session.commit()

    base = f"/api/v1/recordings/{recording.public_id}"
    for caller in ("owner", "view"):
        async with harness.client(people[caller]) as client:
            answers = [
                await client.get(path)
                for path in ("/api/v1/recordings/", base, f"{base}/documents")
            ]
        for answer in answers:
            assert answer.status_code == 200, answer.text
            assert recording.audio_path not in answer.text
            assert "/srv/nojoin-test" not in answer.text


@pytest.mark.anyio
async def test_saving_a_person_answers_with_the_model_the_list_uses(
    harness, people
) -> None:
    owner = people["owner"]
    async with harness.session_maker() as session:
        tag = PeopleTag(name="Client", user_id=owner.id)
        saved = GlobalSpeaker(
            name="Alice Example",
            user_id=owner.id,
            embedding=[0.6, 0.8],
            embedding_version=EMBEDDING_METHOD_VERSION,
        )
        session.add_all([tag, saved])
        await session.commit()

    url = "/api/v1/speakers/"
    async with harness.client(owner) as client:
        created = await client.post(
            url, json={"name": "Bob Example", "tag_ids": [tag.id]}
        )
        assert created.status_code == 200, created.text
        updated = await client.put(
            f"{url}{saved.id}", json={"company": "Acme", "tag_ids": [tag.id]}
        )
        merged = await client.post(
            f"{url}merge",
            json={
                "source_speaker_id": created.json()["id"],
                "target_speaker_id": saved.id,
            },
        )
        [listed] = (await client.get(url)).json()

    for answer in (created, updated, merged):
        assert answer.status_code == 200, answer.text
        assert set(answer.json()) == set(GlobalSpeakerRead.model_fields)
        assert [read["name"] for read in answer.json()["tags"]] == ["Client"]
    assert created.json()["has_voiceprint"] is False
    assert updated.json()["company"] == "Acme"
    assert {**merged.json(), "recording_count": 0} == listed
    assert listed["has_voiceprint"] is True
