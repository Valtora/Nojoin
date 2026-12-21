"""Co-editing a shared meeting: what an editor changes, whose library it lands
in, and the notes conflict that keeps two editors from overwriting each other."""

from __future__ import annotations

import contextvars

import pytest
from sqlmodel import select

from backend.models.recording import Recording
from backend.models.recording_public import serialize_recording_speaker
from backend.models.recording_share import RecordingShare
from backend.models.speaker import GlobalSpeaker, RecordingSpeaker
from backend.models.timeline_note import TimelineNote
from backend.services.recording_access import Access, note_caller_access
from backend.tests.sso_sharing_support import build_harness
from backend.utils.notes_revision import notes_revision
from backend.utils.time import utc_now


@pytest.fixture
async def harness():
    async for built in build_harness():
        yield built


@pytest.fixture
async def meeting(harness):
    owner = await harness.add_user("owner")
    editor = await harness.add_user("editor")
    viewer = await harness.add_user("viewer")
    recording = await harness.add_recording(owner)
    async with harness.session_maker() as session:
        session.add(
            RecordingShare(recording_id=recording.id, user_id=editor.id, level="edit")
        )
        session.add(
            RecordingShare(recording_id=recording.id, user_id=viewer.id, level="view")
        )
        alice = GlobalSpeaker(
            name="Alice",
            user_id=owner.id,
            email="alice@example.org",
            phone_number="+31 6 1234 5678",
            notes="Prefers mornings",
        )
        carol = GlobalSpeaker(name="Carol", user_id=owner.id, email="carol@example.org")
        session.add_all([alice, carol])
        await session.flush()
        session.add(
            RecordingSpeaker(
                recording_id=recording.id,
                diarization_label="SPEAKER_00",
                global_speaker_id=alice.id,
            )
        )
        session.add(
            RecordingSpeaker(
                recording_id=recording.id,
                diarization_label="SPEAKER_01",
                local_name="Dave",
            )
        )
        await session.commit()
        ids = {"alice": alice.id, "carol": carol.id}
    return owner, editor, viewer, recording, ids


def _notes_url(recording) -> str:
    return f"/api/v1/transcripts/{recording.public_id}/notes"


@pytest.mark.anyio
async def test_editor_saves_notes_and_the_owner_sees_them(harness, meeting) -> None:
    owner, editor, _, recording, _ = meeting
    async with harness.client(editor) as client:
        start = (await client.get(_notes_url(recording))).json()
        saved = await client.put(
            _notes_url(recording),
            json={
                "notes": "# Notes\nEditor was here",
                "base_revision": start["notes_revision"],
            },
        )
    assert saved.status_code == 200, saved.text
    assert saved.json()["notes_revision"] == notes_revision("# Notes\nEditor was here")
    async with harness.client(owner) as client:
        assert (await client.get(_notes_url(recording))).json()[
            "notes"
        ] == "# Notes\nEditor was here"


@pytest.mark.anyio
async def test_a_stale_save_gets_a_conflict_with_the_current_notes(
    harness, meeting
) -> None:
    owner, editor, _, recording, _ = meeting
    async with harness.client(editor) as client:
        base = (await client.get(_notes_url(recording))).json()["notes_revision"]
    async with harness.client(owner) as client:
        first = await client.put(
            _notes_url(recording),
            json={"notes": "owner's version", "base_revision": base},
        )
        assert first.status_code == 200
    async with harness.client(editor) as client:
        stale = await client.put(
            _notes_url(recording),
            json={"notes": "editor's version", "base_revision": base},
        )
    assert stale.status_code == 409
    detail = stale.json()["detail"]
    assert detail["code"] == "notes_conflict"
    assert detail["notes"] == "owner's version"
    assert detail["notes_revision"] == notes_revision("owner's version")


@pytest.mark.anyio
async def test_a_save_without_a_base_overwrites_as_before(harness, meeting) -> None:
    owner, _, _, recording, _ = meeting
    async with harness.client(owner) as client:
        saved = await client.put(_notes_url(recording), json={"notes": "plain save"})
    assert saved.status_code == 200


@pytest.mark.anyio
async def test_viewer_cannot_edit(harness, meeting) -> None:
    _, _, viewer, recording, _ = meeting
    async with harness.client(viewer) as client:
        notes = await client.put(_notes_url(recording), json={"notes": "nope"})
        rename = await client.patch(
            f"/api/v1/recordings/{recording.public_id}", json={"name": "Renamed"}
        )
    assert notes.status_code == 403
    assert rename.status_code == 403


@pytest.mark.anyio
async def test_editor_renames_but_cannot_change_the_language(harness, meeting) -> None:
    _, editor, _, recording, _ = meeting
    url = f"/api/v1/recordings/{recording.public_id}"
    async with harness.client(editor) as client:
        renamed = await client.patch(url, json={"name": "Renamed by editor"})
        language = await client.patch(url, json={"transcription_language": "nl"})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == "Renamed by editor"
    assert language.status_code == 403
    async with harness.session_maker() as session:
        stored = await session.get(Recording, recording.id)
    assert stored.transcription_language is None


@pytest.mark.anyio
async def test_owner_only_actions_stay_with_the_owner(harness, meeting) -> None:
    _, editor, _, recording, _ = meeting
    async with harness.client(editor) as client:
        archive = await client.post(f"/api/v1/recordings/{recording.public_id}/archive")
        delete = await client.delete(f"/api/v1/recordings/{recording.public_id}")
        reprocess = await client.post(
            f"/api/v1/recordings/{recording.public_id}/reprocess"
        )
    # Not migrated to sharing: the owner check answers as for any stranger.
    assert archive.status_code == 404
    assert delete.status_code == 404
    assert reprocess.status_code in (404, 422)


@pytest.mark.anyio
async def test_only_the_owner_adds_people_to_their_library(harness, meeting) -> None:
    owner, editor, _, recording, _ = meeting
    url = (
        f"/api/v1/speakers/recordings/{recording.public_id}/speakers/SPEAKER_01/promote"
    )
    async with harness.client(editor) as client:
        refused = await client.post(url)
    assert refused.status_code == 403
    async with harness.client(owner) as client:
        promoted = await client.post(url)
    assert promoted.status_code in (200, 201), promoted.text
    async with harness.session_maker() as session:
        dave = (
            await session.execute(
                select(GlobalSpeaker).where(GlobalSpeaker.name == "Dave")
            )
        ).scalar_one()
    assert dave.user_id == owner.id


@pytest.mark.anyio
async def test_editor_timeline_note_is_attributed_to_the_editor(
    harness, meeting
) -> None:
    _, editor, _, recording, _ = meeting
    async with harness.client(editor) as client:
        created = await client.post(
            f"/api/v1/transcripts/{recording.public_id}/timeline-notes",
            json={"kind": "point", "body": "Decision: ship it", "anchor_ms": 1000},
        )
    assert created.status_code == 201, created.text
    async with harness.session_maker() as session:
        note = (await session.execute(select(TimelineNote))).scalar_one()
    assert note.created_by_user_id == editor.id


@pytest.mark.anyio
async def test_speaker_candidates_offer_only_people_in_the_meeting(
    harness, meeting
) -> None:
    owner, editor, _, recording, ids = meeting
    url = f"/api/v1/speakers/recordings/{recording.public_id}/speaker-candidates"
    async with harness.client(owner) as client:
        mine = (await client.get(url)).json()
    async with harness.client(editor) as client:
        theirs = (await client.get(url)).json()
    assert {person["name"] for person in mine} == {"Alice", "Carol"}
    assert [person["name"] for person in theirs] == ["Alice"]
    assert set(theirs[0]) == {"id", "name", "color"}


@pytest.mark.anyio
async def test_shared_reads_leave_out_the_owners_contact_details(
    harness, meeting
) -> None:
    owner, editor, _, recording, _ = meeting
    url = f"/api/v1/recordings/{recording.public_id}"
    async with harness.client(owner) as client:
        own = (await client.get(url)).json()
    async with harness.client(editor) as client:
        shared = (await client.get(url)).json()

    def alice(read):
        return next(
            speaker["global_speaker"]
            for speaker in read["speakers"]
            if speaker["global_speaker"]
            and speaker["global_speaker"]["name"] == "Alice"
        )

    assert alice(own)["email"] == "alice@example.org"
    assert alice(own)["notes"] == "Prefers mornings"
    assert alice(shared)["email"] is None
    assert alice(shared)["phone_number"] is None
    assert alice(shared)["notes"] is None


def _alice_as_read(*, owner: bool):
    """A linked speaker as a read serialises it, in a fresh context."""
    if owner:
        note_caller_access(Access.OWNER)
    stamps = {"created_at": utc_now(), "updated_at": utc_now()}
    speaker = RecordingSpeaker(
        id=1,
        recording_id=1,
        diarization_label="SPEAKER_00",
        global_speaker_id=1,
        **stamps,
    )
    speaker.global_speaker = GlobalSpeaker(
        id=1,
        name="Alice",
        user_id=1,
        email="alice@example.org",
        phone_number="+31 6 1234 5678",
        notes="Prefers mornings",
        **stamps,
    )
    person = serialize_recording_speaker(speaker, recording_public_id="rec-1")
    assert person.global_speaker is not None
    return person.global_speaker


def test_a_read_that_resolved_no_access_leaves_out_contact_details() -> None:
    """A read that never resolved the caller's level fails closed (#1289)."""
    unresolved = contextvars.Context().run(_alice_as_read, owner=False)
    assert (unresolved.name, unresolved.email) == ("Alice", None)
    assert (unresolved.phone_number, unresolved.notes) == (None, None)

    owned = contextvars.Context().run(_alice_as_read, owner=True)
    assert (owned.email, owned.notes) == ("alice@example.org", "Prefers mornings")


async def _speaker(harness, recording, label: str) -> RecordingSpeaker:
    async with harness.session_maker() as session:
        return (
            await session.execute(
                select(RecordingSpeaker).where(
                    RecordingSpeaker.recording_id == recording.id,
                    RecordingSpeaker.diarization_label == label,
                )
            )
        ).scalar_one()


@pytest.mark.anyio
async def test_editor_name_links_someone_already_in_the_meeting(
    harness, meeting
) -> None:
    _, editor, _, recording, ids = meeting
    async with harness.client(editor) as client:
        response = await client.put(
            f"/api/v1/speakers/recordings/{recording.public_id}",
            json={"diarization_label": "SPEAKER_01", "global_speaker_name": "Alice"},
        )
    assert response.status_code == 200, response.text
    assert (await _speaker(harness, recording, "SPEAKER_01")).global_speaker_id == ids[
        "alice"
    ]


@pytest.mark.anyio
async def test_editor_name_for_anyone_else_stays_on_the_meeting(
    harness, meeting
) -> None:
    _, editor, _, recording, ids = meeting
    async with harness.session_maker() as session:
        # Carol is in the owner's library but not in this meeting, and the
        # editor keeps a Carol of their own: neither is linked.
        session.add(GlobalSpeaker(name="Carol", user_id=editor.id))
        await session.commit()
    async with harness.client(editor) as client:
        response = await client.put(
            f"/api/v1/speakers/recordings/{recording.public_id}",
            json={"diarization_label": "SPEAKER_01", "global_speaker_name": "Carol"},
        )
    assert response.status_code == 200, response.text
    speaker = await _speaker(harness, recording, "SPEAKER_01")
    assert speaker.global_speaker_id is None
    assert speaker.local_name == "Carol"
    async with harness.session_maker() as session:
        owners_people = (
            (
                await session.execute(
                    select(GlobalSpeaker.name).where(
                        GlobalSpeaker.user_id == recording.user_id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert sorted(owners_people) == ["Alice", "Carol"]


@pytest.mark.anyio
async def test_owner_name_links_anyone_in_their_library(harness, meeting) -> None:
    owner, _, _, recording, ids = meeting
    async with harness.client(owner) as client:
        response = await client.put(
            f"/api/v1/speakers/recordings/{recording.public_id}",
            json={"diarization_label": "SPEAKER_01", "global_speaker_name": "Carol"},
        )
    assert response.status_code == 200, response.text
    assert (await _speaker(harness, recording, "SPEAKER_01")).global_speaker_id == ids[
        "carol"
    ]


@pytest.mark.anyio
async def test_editor_picks_only_people_in_the_meeting_by_id(harness, meeting) -> None:
    owner, editor, _, recording, ids = meeting
    from fastapi import HTTPException

    from backend.services.recording_access import require_person_in_reach

    async with harness.session_maker() as session:
        loaded = await session.get(Recording, recording.id)
        await require_person_in_reach(session, loaded, editor.id, ids["alice"])
        await require_person_in_reach(session, loaded, owner.id, ids["carol"])
        with pytest.raises(HTTPException) as refused:
            await require_person_in_reach(session, loaded, editor.id, ids["carol"])
    assert refused.value.status_code == 404


@pytest.mark.anyio
async def test_editor_runs_ai_analysis_on_their_own_settings_and_budget(
    harness, meeting, stub_celery_dispatch
) -> None:
    _, editor, viewer, recording, _ = meeting
    url = f"/api/v1/transcripts/{recording.public_id}/analytics/ai/generate"
    async with harness.client(viewer) as client:
        refused = await client.post(url)
    async with harness.client(editor) as client:
        started = await client.post(url)
    assert refused.status_code == 403
    assert started.status_code == 200, started.text
    assert stub_celery_dispatch == [
        (
            "backend.worker.tasks.compute_meeting_analysis_task",
            [recording.id, editor.id],
            None,
        )
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("shelf", ["is_archived", "is_deleted"])
async def test_a_put_away_meeting_is_read_only_and_the_owner_can_be_asked(
    harness, meeting, shelf: str
) -> None:
    owner, editor, _, recording, _ = meeting
    detail_url = f"/api/v1/recordings/{recording.public_id}"
    ask_url = f"/api/v1/recordings/{recording.public_id}/shares/me/restore-request"
    async with harness.client(editor) as client:
        too_early = await client.post(ask_url)
    assert too_early.status_code == 409

    async with harness.session_maker() as session:
        stored = await session.get(Recording, recording.id)
        setattr(stored, shelf, True)
        await session.commit()

    async with harness.client(editor) as client:
        detail = await client.get(detail_url)
        edit = await client.put(
            f"/api/v1/transcripts/{recording.public_id}/notes", json={"notes": "Late"}
        )
        first = await client.post(ask_url)
        again = await client.post(ask_url)
    assert detail.status_code == 200 and detail.json()["access"] == "view"
    assert edit.status_code == 403
    assert first.status_code == 200 and first.json()["already_asked"] is False
    assert again.json() == {"task_id": first.json()["task_id"], "already_asked": True}

    async with harness.client(owner) as client:
        tasks = await client.get(
            "/api/v1/tasks/", params={"recording_id": recording.public_id}
        )
    verb = "unarchive" if shelf == "is_archived" else "restore"
    assert [task["title"] for task in tasks.json()] == [
        f'editor asks you to {verb} "{recording.name}"'
    ]


async def _owner_tasks(harness, owner, recording) -> list[dict]:
    async with harness.client(owner) as client:
        response = await client.get(
            "/api/v1/tasks/",
            params={"recording_id": recording.public_id, "status": "all"},
        )
    return response.json()


@pytest.mark.anyio
async def test_one_ask_per_meeting_and_kind_completed_when_it_comes_back(
    harness, meeting
) -> None:
    owner, editor, viewer, recording, _ = meeting
    ask_url = f"/api/v1/recordings/{recording.public_id}/shares/me/restore-request"
    async with harness.client(owner) as client:
        await client.post(f"/api/v1/recordings/{recording.public_id}/archive")
    async with harness.client(editor) as client:
        first = await client.post(ask_url)
    # Renaming the meeting changes the task title it would get, not the ask.
    async with harness.session_maker() as session:
        stored = await session.get(Recording, recording.id)
        stored.name = "Renamed sync"
        await session.commit()
    async with harness.client(viewer) as client:
        renamed = await client.post(ask_url)
    assert first.json()["already_asked"] is False
    assert renamed.json() == {"task_id": first.json()["task_id"], "already_asked": True}

    # Binned now too: bringing it out of the bin is another kind of ask.
    async with harness.client(owner) as client:
        await client.post(f"/api/v1/recordings/{recording.public_id}/soft-delete")
    async with harness.client(viewer) as client:
        restore = await client.post(ask_url)
    assert restore.json()["already_asked"] is False
    assert restore.json()["task_id"] != first.json()["task_id"]

    async with harness.client(owner) as client:
        restored = await client.post(
            f"/api/v1/recordings/{recording.public_id}/restore"
        )
    assert restored.status_code == 200, restored.text
    tasks = await _owner_tasks(harness, owner, recording)
    assert len(tasks) == 2
    assert all(task["completed_at"] is not None for task in tasks)

    # Put away again later, the meeting can be asked for again.
    async with harness.client(owner) as client:
        await client.post(f"/api/v1/recordings/{recording.public_id}/archive")
    async with harness.client(editor) as client:
        again = await client.post(ask_url)
    assert again.json()["already_asked"] is False


# --- the owner's voiceprints and contact details stay theirs ------------------

ALICE_VOICE = [1.0, 0.0, 0.0, 0.0]
# Close enough to Alice's voice for the drift guard to fold it in.
SPEAKER_VOICE = [0.9, 0.1, 0.0, 0.0]


async def _give_voices(harness, recording, ids, *, alice: list[float] | None) -> None:
    """SPEAKER_01 gets a voiceprint with enough speech to found one; Alice
    gets ``alice`` (None: no voiceprint yet)."""
    async with harness.session_maker() as session:
        speaker = (
            await session.execute(
                select(RecordingSpeaker).where(
                    RecordingSpeaker.recording_id == recording.id,
                    RecordingSpeaker.diarization_label == "SPEAKER_01",
                )
            )
        ).scalar_one()
        speaker.embedding = list(SPEAKER_VOICE)
        speaker.embedding_version = 2
        speaker.embedding_speech_seconds = 30.0
        person = await session.get(GlobalSpeaker, ids["alice"])
        person.embedding = list(alice) if alice else None
        person.embedding_version = 2 if alice else None
        person.title = "Head of Design"
        person.company = "Example Ltd"
        await session.commit()


async def _alice_voice(harness, ids) -> list[float] | None:
    async with harness.session_maker() as session:
        person = await session.get(GlobalSpeaker, ids["alice"])
        return list(person.embedding) if person.embedding else None


async def _link_to_alice(harness, user, recording):
    async with harness.client(user) as client:
        response = await client.put(
            f"/api/v1/speakers/recordings/{recording.public_id}",
            json={"diarization_label": "SPEAKER_01", "global_speaker_name": "Alice"},
        )
    assert response.status_code == 200, response.text
    (linked,) = [s for s in response.json() if s["diarization_label"] == "SPEAKER_01"]
    return linked


@pytest.mark.anyio
async def test_an_editors_link_gives_the_owners_person_no_voiceprint(
    harness, meeting
) -> None:
    owner, editor, _, recording, ids = meeting
    await _give_voices(harness, recording, ids, alice=None)

    linked = await _link_to_alice(harness, editor, recording)

    assert linked["global_speaker_id"] == ids["alice"]
    assert linked["library_voiceprint"] is None
    assert await _alice_voice(harness, ids) is None

    # The owner's own link still saves it, as before.
    linked = await _link_to_alice(harness, owner, recording)
    assert linked["library_voiceprint"]["status"] == "saved"
    assert await _alice_voice(harness, ids) == SPEAKER_VOICE


@pytest.mark.anyio
async def test_an_editors_link_leaves_the_owners_voiceprint_unblended(
    harness, meeting
) -> None:
    owner, editor, _, recording, ids = meeting
    await _give_voices(harness, recording, ids, alice=ALICE_VOICE)

    await _link_to_alice(harness, editor, recording)
    assert await _alice_voice(harness, ids) == ALICE_VOICE

    linked = await _link_to_alice(harness, owner, recording)
    assert linked["library_voiceprint"]["status"] == "folded"
    assert await _alice_voice(harness, ids) != ALICE_VOICE


@pytest.mark.anyio
async def test_an_editors_link_is_still_judged_against_the_voiceprint(
    harness, meeting
) -> None:
    from backend.models.speaker import RecordingSpeakerDriftRefusal

    _, editor, _, recording, ids = meeting
    await _give_voices(harness, recording, ids, alice=[0.0, 0.0, 1.0, 0.0])

    await _link_to_alice(harness, editor, recording)

    async with harness.session_maker() as session:
        refused = (
            (
                await session.execute(
                    select(RecordingSpeakerDriftRefusal.global_speaker_id)
                )
            )
            .scalars()
            .all()
        )
    # A voice unlike Alice's stays out of any later rebuild of hers.
    assert refused == [ids["alice"]]
    assert await _alice_voice(harness, ids) == [0.0, 0.0, 1.0, 0.0]


@pytest.fixture
def as_connector(monkeypatch, harness):
    """Call MCP tools as ``user`` against the harness database."""
    import backend.core.db as core_db
    from backend.core.security import MCP_READ_SCOPE, MCP_WRITE_SCOPE
    from backend.mcp_server.auth import current_mcp_scopes, current_mcp_user

    monkeypatch.setattr(core_db, "async_session_maker", harness.session_maker)

    def bind(user) -> None:
        current_mcp_user.set(user)
        current_mcp_scopes.set(frozenset({MCP_READ_SCOPE, MCP_WRITE_SCOPE}))

    return bind


@pytest.mark.anyio
async def test_the_connectors_naming_leaves_the_owners_voiceprint_to_them(
    harness, meeting, as_connector
) -> None:
    from backend.mcp_server.tools_people import set_speaker_name

    owner, editor, _, recording, ids = meeting
    await _give_voices(harness, recording, ids, alice=None)

    as_connector(editor)
    named = await set_speaker_name(recording.public_id, "SPEAKER_01", "Alice")
    assert named["linked_person"] == "Alice"
    assert named["library_voiceprint"] is None
    assert await _alice_voice(harness, ids) is None

    as_connector(owner)
    named = await set_speaker_name(recording.public_id, "SPEAKER_01", "Alice")
    assert named["library_voiceprint"]["status"] == "saved"
    assert await _alice_voice(harness, ids) == SPEAKER_VOICE


@pytest.mark.anyio
async def test_the_connectors_speakers_leave_out_the_owners_contact_details(
    harness, meeting, as_connector
) -> None:
    from backend.mcp_server.tools_people import get_speakers

    owner, editor, _, recording, ids = meeting
    await _give_voices(harness, recording, ids, alice=None)

    def alice(result):
        (speaker,) = [s for s in result["speakers"] if s["person"]]
        return speaker["person"]

    as_connector(owner)
    assert alice(await get_speakers(recording.public_id)) == {
        "id": ids["alice"],
        "name": "Alice",
        "title": "Head of Design",
        "company": "Example Ltd",
    }
    as_connector(editor)
    assert alice(await get_speakers(recording.public_id)) == {
        "id": ids["alice"],
        "name": "Alice",
    }


@pytest.mark.anyio
async def test_a_line_an_editor_moves_does_not_teach_the_owners_person(
    harness, meeting, stub_celery_dispatch
) -> None:
    from backend.models.transcript import Transcript

    owner, editor, _, recording, _ = meeting
    async with harness.session_maker() as session:
        transcript = (
            await session.execute(
                select(Transcript).where(Transcript.recording_id == recording.id)
            )
        ).scalar_one()
        transcript.segments = [
            {"start": 0.0, "end": 4.0, "speaker": "SPEAKER_00", "text": "Hello"},
            {"start": 6.0, "end": 10.0, "speaker": "SPEAKER_00", "text": "Again"},
        ]
        await session.commit()

    async def move_line_to_dave(user, index: int) -> list:
        stub_celery_dispatch.clear()
        async with harness.client(user) as client:
            response = await client.put(
                f"/api/v1/transcripts/{recording.public_id}/segments/{index}",
                json={"new_speaker_name": "Dave", "diarization_label": "SPEAKER_01"},
            )
        assert response.status_code == 200, response.text
        return [
            (args, kwargs)
            for name, args, kwargs in stub_celery_dispatch
            if name == "backend.worker.tasks.update_speaker_embedding_task"
        ]

    (editor_dispatch,) = await move_line_to_dave(editor, 0)
    assert editor_dispatch[1] == {"teach_person": False}
    (owner_dispatch,) = await move_line_to_dave(owner, 1)
    # The owner's call is unchanged, so an older worker still takes it.
    assert owner_dispatch[1] is None
