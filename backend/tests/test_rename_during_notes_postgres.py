"""A speaker changed while a model answers is as they are now in what is saved.

The prompt names each speaker as they were when it was built, and a model takes
minutes to answer. The change is made here from inside the model call, through
the same HTTP routes as the app, for both ways notes are written, Regenerate
Notes and the automatic stage (#1318), and for Infer Speakers.

Runs on PostgreSQL: the change and the save meet on the transcript's row lock.
Every name here is made up.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import event, text
from sqlmodel import Session, col, select

import backend.worker.tasks as tasks_module
from backend.models.recording import (
    SPEAKER_INFERENCE_STEP,
    ClientStatus,
    Recording,
    RecordingStatus,
)
from backend.models.speaker import RecordingSpeaker
from backend.models.timeline_note import TimelineNote
from backend.models.transcript import Transcript
from backend.tests.test_capture_stop_publication import _wait_for_lock_wait
from backend.tests.test_meeting_edge_toggle import _run_live_edge_refresh
from backend.tests.test_people_rename_merge_postgres import (
    Database,
    Speaker,
    _meeting,
    _merge,
    _notes,
    _person,
    _rename,
)
from backend.tests.test_people_rename_merge_postgres import (
    anyio_backend as anyio_backend,
)
from backend.tests.test_people_rename_merge_postgres import client as client
from backend.tests.test_people_rename_merge_postgres import db as db
from backend.tests.test_reprocess_running_edits import EDITOR
from backend.tests.test_speaker_edit_races import _is_free
from backend.utils.canonical_pipeline.constants import _load_transcript
from backend.utils.canonical_pipeline.notes_propagation import names_since_prompt
from backend.utils.generation_claim import NOTES_RUN
from backend.utils.generation_run import acquire_run
from backend.utils.held_processing_step import HELD_STEP_KEY
from backend.utils.meeting_intelligence import AutomaticMeetingIntelligenceResult
from backend.utils.notes_speaker_labels import shown_names
from backend.utils.speaker_name_suggestions import (
    build_mapping_based_speaker_suggestions,
)
from backend.utils.status_manager import update_recording_status
from backend.worker.tasks import side_runs
from backend.worker.tasks.final_publication import record_failed_run
from backend.worker.tasks.speaker_name_apply import speakers_as_they_are

# Generated notes are indexed for search, which embeds them (#689).
pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("stub_text_embedding")]

ALICE, BOB, CAROL = "Alice Example", "Bob Example", "Carol Example"
USER_NOTE = f"Ask {ALICE} and {BOB} for the figures"
BODY = f"## Summary\n\n{ALICE} opened and {BOB} agreed."

SETTINGS = {"llm_provider": "anthropic", "anthropic_model": "claude-test"}

Change = Callable[[], Awaitable[Any]]

UNNAMED_SPEAKERS = [
    Speaker("SPEAKER_00", fields={"name": "Speaker 1"}),
    Speaker("SPEAKER_01", fields={"name": "Speaker 2"}),
]


def _public_id(db: Database, recording_id: int) -> str:
    with Session(db.engine) as session:
        return str(session.get_one(Recording, recording_id).public_id)


async def _rename_here(
    client: AsyncClient, db: Database, recording_id: int, label: str, name: str
) -> None:
    response = await client.put(
        f"/api/v1/speakers/recordings/{_public_id(db, recording_id)}",
        json={"diarization_label": label, "global_speaker_name": name},
    )
    assert response.status_code == 200, response.text


async def _merge_here(
    client: AsyncClient, db: Database, recording_id: int, source: str, target: str
) -> None:
    response = await client.post(
        f"/api/v1/speakers/recordings/{_public_id(db, recording_id)}/merge",
        json={"source_speaker_label": source, "target_speaker_label": target},
    )
    assert response.status_code == 200, response.text


async def _delete_here(
    client: AsyncClient, db: Database, recording_id: int, label: str
) -> None:
    response = await client.delete(
        f"/api/v1/speakers/recordings/{_public_id(db, recording_id)}/speakers/{label}"
    )
    assert response.status_code == 200, response.text


async def _split_here(
    client: AsyncClient, db: Database, recording_id: int, label: str, name: str
) -> None:
    """Give the meeting's first line to somebody new."""
    public_id = _public_id(db, recording_id)
    first = {"recording_id": public_id, "start": 0.0, "end": 4.0}
    response = await client.post(
        f"/api/v1/speakers/recordings/{public_id}/speakers/{label}/split",
        json={"new_speaker_name": name, "segments": [first]},
    )
    assert response.status_code == 200, response.text


@dataclass(frozen=True)
class Run:
    """How the notes are written, and what the model answers."""

    automatic: bool
    body: str = BODY
    mapping: dict[str, str] = field(default_factory=dict)


async def _run_task(  # noqa: PLR0913 - the harness, then the task's own arguments
    db: Database,
    monkeypatch: pytest.MonkeyPatch,
    task: Any,
    llm: Any,
    *args: Any,
    **kwargs: Any,
) -> None:
    monkeypatch.setattr(
        "backend.processing.llm_backends.factory.get_llm_backend",
        lambda *_, **__: llm,
    )
    monkeypatch.setattr(tasks_module.config_manager, "get_all", lambda: SETTINGS)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-valid")
    monkeypatch.setattr(tasks_module, "get_sync_session", lambda: Session(db.engine))
    task._session = None
    try:
        await asyncio.to_thread(task.run, *args, **kwargs)
    finally:
        if task._session is not None:
            task._session.close()
        task._session = None


async def _write_notes(
    db: Database,
    monkeypatch: pytest.MonkeyPatch,
    recording_id: int,
    change: Change,
    run: Run,
) -> str:
    """Run the notes task, making ``change`` while the model is answering."""
    loop = asyncio.get_running_loop()
    with Session(db.engine) as session:
        session.add(
            TimelineNote(
                recording_id=recording_id,
                created_by_user_id=db.owner.id,
                kind="head",
                body=USER_NOTE,
            )
        )
        transcript = acquire_run(session, recording_id, NOTES_RUN)
        assert transcript is not None
        token = str(transcript.notes_run_id)
        session.commit()

    def answer() -> None:
        asyncio.run_coroutine_threadsafe(change(), loop).result(timeout=30)

    class FakeLLM:
        def generate_meeting_notes(self, *_: Any, **__: Any) -> str:
            answer()
            return run.body

        def generate_meeting_intelligence(self, *_: Any, **__: Any) -> Any:
            answer()
            return AutomaticMeetingIntelligenceResult(
                speaker_mapping=run.mapping,
                title=f"{ALICE} and {BOB}",
                notes_markdown=run.body,
                gist=f"{ALICE} and {BOB} planned the launch.",
            )

    task: Any = (
        tasks_module.generate_meeting_intelligence_task
        if run.automatic
        else tasks_module.generate_notes_task
    )
    await _run_task(db, monkeypatch, task, FakeLLM(), recording_id, notes_run_id=token)
    with Session(db.engine) as session:
        row = session.exec(
            select(Transcript).where(Transcript.recording_id == recording_id)
        ).one()
        assert (row.notes_status, row.error_message) == ("completed", None)
    return _notes(db, recording_id)


AUTOMATIC = pytest.mark.parametrize(
    "automatic", [False, True], ids=["regenerated", "automatic"]
)


@AUTOMATIC
@pytest.mark.parametrize(
    "act", ["rename-here", "rename-person", "merge-here", "merge-people", "swap"]
)
async def test_the_notes_are_saved_with_the_names_of_that_moment(
    db: Database, client: AsyncClient, monkeypatch, act: str, automatic: bool
) -> None:
    alice, bob, carol = (_person(db, name) for name in (ALICE, BOB, CAROL))
    recording_id = _meeting(
        db, [Speaker("SPEAKER_00", alice), Speaker("SPEAKER_01", bob)]
    )

    async def change() -> None:
        match act:
            case "rename-here":
                await _rename_here(client, db, recording_id, "SPEAKER_00", CAROL)
            case "rename-person":
                assert (await _rename(client, alice, "Alicia Example")).is_success
            case "merge-here":
                await _merge_here(client, db, recording_id, "SPEAKER_01", "SPEAKER_00")
            case "merge-people":
                assert (await _merge(client, alice, carol)).is_success
            case "swap":
                await _rename_here(client, db, recording_id, "SPEAKER_00", BOB)
                await _rename_here(client, db, recording_id, "SPEAKER_01", ALICE)

    first, second = {
        "rename-here": (CAROL, BOB),
        "rename-person": ("Alicia Example", BOB),
        "merge-here": (ALICE, ALICE),
        "merge-people": (CAROL, BOB),
        "swap": (BOB, ALICE),
    }[act]

    notes = await _write_notes(db, monkeypatch, recording_id, change, Run(automatic))

    generated, own = notes.split("\n\n## User Notes")
    assert generated == f"## Summary\n\n{first} opened and {second} agreed."
    assert USER_NOTE in own
    if automatic:
        with Session(db.engine) as session:
            recording = session.get_one(Recording, recording_id)
            assert recording.name == f"{first} and {second}"
            assert recording.gist == f"{first} and {second} planned the launch."


async def test_a_name_the_model_gave_follows_the_users_rename(
    db: Database, client: AsyncClient, monkeypatch
) -> None:
    """The prompt showed a label, the model called it Alice, the user Carol."""
    recording_id = _meeting(
        db,
        [
            Speaker("SPEAKER_00", fields={"name": "Speaker 1"}),
            Speaker("SPEAKER_01", fields={"name": "Speaker 2"}),
        ],
    )

    notes = await _write_notes(
        db,
        monkeypatch,
        recording_id,
        lambda: _rename_here(client, db, recording_id, "SPEAKER_00", CAROL),
        Run(
            automatic=True,
            body=f"## Summary\n\n{ALICE} opened, SPEAKER_00 closed, SPEAKER_01 left.",
            mapping={"SPEAKER_00": ALICE},
        ),
    )

    assert notes.startswith(
        f"## Summary\n\n{CAROL} opened, {CAROL} closed, Speaker 2 left."
    )
    with Session(db.engine) as session:
        named = session.exec(
            select(RecordingSpeaker.local_name)
            .where(RecordingSpeaker.recording_id == recording_id)
            .where(RecordingSpeaker.diarization_label == "SPEAKER_00")
        ).one()
        assert named == CAROL


async def test_a_speaker_deleted_while_the_notes_are_written_costs_only_their_name(
    db: Database, client: AsyncClient, monkeypatch
) -> None:
    recording_id = _meeting(db, UNNAMED_SPEAKERS)

    notes = await _write_notes(
        db,
        monkeypatch,
        recording_id,
        lambda: _delete_here(client, db, recording_id, "SPEAKER_00"),
        Run(automatic=True, mapping={"SPEAKER_00": ALICE, "SPEAKER_01": BOB}),
    )

    assert notes.startswith(BODY)
    assert _names(db, recording_id) == {"SPEAKER_01": BOB}


def _names(db: Database, recording_id: int) -> dict[str, str | None]:
    """The name of each speaker the meeting shows."""
    with Session(db.engine) as session:
        rows = session.exec(
            select(RecordingSpeaker)
            .where(RecordingSpeaker.recording_id == recording_id)
            .where(col(RecordingSpeaker.merged_into_id).is_(None))
        )
        return {row.diarization_label: row.local_name for row in rows}


async def _infer(
    db: Database,
    monkeypatch: pytest.MonkeyPatch,
    recording_id: int,
    meanwhile: Callable[[], Any],
) -> None:
    """Infer the speakers of a finished meeting, with ``meanwhile`` in the model call."""
    with Session(db.engine) as session:
        recording = session.get_one(Recording, recording_id)
        recording.status = RecordingStatus.PROCESSING
        recording.processing_step = SPEAKER_INFERENCE_STEP
        session.commit()

    class FakeLLM:
        def infer_speaker_suggestions(self, *_: Any, **__: Any) -> Any:
            meanwhile()
            return build_mapping_based_speaker_suggestions(
                {"SPEAKER_00": CAROL, "SPEAKER_01": BOB},
                segments=[],
                eligible_labels=["SPEAKER_00", "SPEAKER_01"],
            )

    reads: list[bool] = []

    def read_under_the_lock(session: Session, recording_id: int) -> Any:
        speakers = speakers_as_they_are(session, recording_id)
        reads.append(_is_free(db.engine, "transcripts"))
        return speakers

    monkeypatch.setattr(
        "backend.worker.tasks.intelligence.speakers_as_they_are", read_under_the_lock
    )
    task: Any = tasks_module.infer_speakers_task
    await _run_task(db, monkeypatch, task, FakeLLM(), recording_id)

    assert reads == [False], "a speaker could change before the names were saved"
    with Session(db.engine) as session:
        recording = session.get_one(Recording, recording_id)
        assert (
            recording.status,
            recording.processing_step,
            recording.client_status,
        ) == (RecordingStatus.PROCESSED, "Completed", ClientStatus.IDLE)


@pytest.mark.parametrize(
    ("act", "names"),
    [
        ("delete", {"SPEAKER_01": BOB}),
        ("merge", {"SPEAKER_01": BOB}),
        ("rename", {"SPEAKER_00": ALICE, "SPEAKER_01": BOB}),
        ("split", {"SPEAKER_00": CAROL, "SPEAKER_01": BOB, "new": ALICE}),
        ("delete the person", {"SPEAKER_00": CAROL, "SPEAKER_01": BOB}),
    ],
)
async def test_a_speaker_changed_while_they_are_inferred_leaves_the_others_names(
    db: Database, client: AsyncClient, monkeypatch, act: str, names: dict[str, str]
) -> None:
    """The meeting stayed in processing, and no name was kept."""
    bob = _person(db, BOB)
    recording_id = _meeting(db, UNNAMED_SPEAKERS)
    loop = asyncio.get_running_loop()

    async def change() -> None:
        match act:
            case "delete":
                await _delete_here(client, db, recording_id, "SPEAKER_00")
            case "merge":
                await _merge_here(client, db, recording_id, "SPEAKER_00", "SPEAKER_01")
            case "rename":
                await _rename_here(client, db, recording_id, "SPEAKER_00", ALICE)
            case "split":
                await _split_here(client, db, recording_id, "SPEAKER_00", ALICE)
            case "delete the person":
                assert (await client.delete(f"/api/v1/speakers/{bob}")).is_success

    await _infer(
        db,
        monkeypatch,
        recording_id,
        lambda: asyncio.run_coroutine_threadsafe(change(), loop).result(timeout=30),
    )

    found = _names(db, recording_id)
    assert {
        label if label in ("SPEAKER_00", "SPEAKER_01") else "new": name
        for label, name in found.items()
    } == names


async def test_a_name_found_without_a_model_is_saved_under_the_lock_too(
    db: Database, monkeypatch
) -> None:
    line = {"start": 0.0, "end": 4.0, "speaker": "SPEAKER_00", "text": f"I'm {ALICE}."}
    recording_id = _meeting(db, UNNAMED_SPEAKERS, segments=[line])
    monkeypatch.setitem(SETTINGS, "llm_provider", "")

    await _infer(db, monkeypatch, recording_id, lambda: pytest.fail("asked a model"))

    assert _names(db, recording_id)["SPEAKER_00"] == ALICE


def _fail_the_next_commit(session: Session) -> None:
    """As when the person a speaker was matched to is deleted at that moment."""

    @event.listens_for(session, "before_commit", once=True)
    def break_a_foreign_key(session: Session) -> None:
        session.add(RecordingSpeaker(recording_id=-1, diarization_label="gone"))


async def test_names_that_cannot_be_saved_leave_the_meeting_as_it_was(
    db: Database, monkeypatch
) -> None:
    recording_id = _meeting(db, UNNAMED_SPEAKERS)
    task: Any = tasks_module.infer_speakers_task

    await _infer(
        db, monkeypatch, recording_id, lambda: _fail_the_next_commit(task.session)
    )

    assert _names(db, recording_id) == {"SPEAKER_00": None, "SPEAKER_01": None}


def _fail_the_run(session: Session, recording_id: int) -> None:
    record_failed_run(session, recording_id, None, RuntimeError("lost"), staged=False)


def _finish_the_inference(session: Session, recording_id: int) -> None:
    recording = session.get(Recording, recording_id)
    tasks_module._complete_speaker_inference_task(session, recording)


def _release_the_hold(session: Session, recording_id: int) -> None:
    holds = side_runs.side_run_holds(session)
    side_runs.release_stranded_holds(session, holds, live_task_ids=set())


@pytest.mark.parametrize(
    ("hand_back", "meanwhile", "ends"),
    [
        (_finish_the_inference, RecordingStatus.PROCESSING, RecordingStatus.PROCESSED),
        (_release_the_hold, RecordingStatus.PROCESSING, RecordingStatus.PROCESSED),
        (
            update_recording_status,
            RecordingStatus.PROCESSING,
            RecordingStatus.PROCESSED,
        ),
        (_fail_the_run, RecordingStatus.PROCESSING, RecordingStatus.PROCESSED),
        # Its hold was released, and a reprocess queued.
        (_finish_the_inference, RecordingStatus.QUEUED, RecordingStatus.QUEUED),
        (_release_the_hold, RecordingStatus.QUEUED, RecordingStatus.QUEUED),
        (update_recording_status, RecordingStatus.QUEUED, RecordingStatus.QUEUED),
    ],
)
async def test_a_meeting_is_handed_back_under_its_transcripts_lock(
    db: Database,
    hand_back: Callable[[Session, int], None],
    meanwhile: RecordingStatus,
    ends: RecordingStatus,
) -> None:
    """Finishing notes, a deletion and Infer Speakers lock the transcript, then the
    recording. A task that held the recording by then would deadlock with them."""
    recording_id = _meeting(db, UNNAMED_SPEAKERS)
    with Session(db.engine) as session:
        recording = session.get_one(Recording, recording_id)
        recording.status = RecordingStatus.PROCESSING
        transcript = _load_transcript(session, recording_id)
        assert transcript is not None
        # Each makes the end of a run write the transcript too.
        transcript.settling_state = {HELD_STEP_KEY: "Notes failed"}
        transcript.meeting_edge_error_message = "No answer"
        recording.processing_step = SPEAKER_INFERENCE_STEP
        session.commit()

    def run() -> None:
        with db.engine.connect() as connection:
            connection.execute(text(f"SET application_name = '{EDITOR}'"))
            connection.commit()
            with Session(connection) as session:
                hand_back(session, recording_id)

    with Session(db.engine) as finishing:
        _load_transcript(finishing, recording_id, lock=True)
        handing_back = asyncio.create_task(asyncio.to_thread(run))
        await asyncio.to_thread(_wait_for_lock_wait, db.engine, EDITOR)
        assert _is_free(db.engine, "recordings", f"id = {recording_id}")
        recording = finishing.get_one(Recording, recording_id)
        recording.name, recording.status = "Named by the notes", meanwhile
        finishing.commit()
    await handing_back

    with Session(db.engine) as session:
        recording = session.get_one(Recording, recording_id)
        assert (recording.name, recording.status) == ("Named by the notes", ends)


async def test_guidance_that_cannot_be_saved_does_not_stay_updating(
    db: Database, monkeypatch, fake_single_flight
) -> None:
    recording_id = _meeting(db, UNNAMED_SPEAKERS)
    with Session(db.engine) as session:
        session.get_one(Recording, recording_id).status = RecordingStatus.UPLOADING
        session.commit()

        class FakeLLM:
            def generate_meeting_edge(self, *_: Any, **__: Any) -> str:
                _fail_the_next_commit(session)
                return "Guidance"

        _run_live_edge_refresh(monkeypatch, session, FakeLLM())

    with Session(db.engine) as session:
        status = select(Transcript.meeting_edge_status).where(
            Transcript.recording_id == recording_id
        )
        assert session.exec(status).one() == tasks_module.MEETING_EDGE_STATUS_ERROR


@AUTOMATIC
async def test_notes_nobody_renamed_are_saved_as_written(
    db: Database, client: AsyncClient, monkeypatch, automatic: bool
) -> None:
    recording_id = _meeting(
        db,
        [
            Speaker("SPEAKER_00", _person(db, ALICE)),
            Speaker("SPEAKER_01", fields={"name": "Speaker 2"}),
        ],
    )

    async def nothing() -> None:
        return None

    body = f"## Summary\n\n{ALICE} asked SPEAKER_01, who is not {BOB}."
    notes = await _write_notes(
        db, monkeypatch, recording_id, nothing, Run(automatic, body)
    )

    assert notes.startswith(f"## Summary\n\n{ALICE} asked Speaker 2, who is not {BOB}.")


NAMED, UNNAMED = {"local_name": ALICE}, {"name": "Speaker 1"}


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        pytest.param(
            [UNNAMED, NAMED],
            lambda first, second: setattr(second, "merged_into_id", first.id),
            f"{ALICE} agreed with Speaker 1.",
            id="merged-into-an-unnamed-speaker-keeps-the-name",
        ),
        pytest.param(
            [{"name": "Speaker 1", "local_name": BOB}, NAMED],
            lambda first, second: second.sqlmodel_update(
                {"local_name": None, "name": "Speaker 2"}
            ),
            "Speaker 2 agreed with Speaker 2.",
            id="a-dismissed-name-goes",
        ),
        pytest.param(
            [NAMED, NAMED],
            lambda first, second: setattr(second, "local_name", BOB),
            f"{ALICE} agreed with {BOB}.",
            id="one-of-two-who-shared-a-name-leaves-it",
        ),
        pytest.param(
            [NAMED, NAMED],
            lambda first, second: [
                setattr(speaker, "local_name", BOB) for speaker in (first, second)
            ],
            f"{BOB} agreed with {BOB}.",
            id="both-who-shared-a-name-take-the-new-one",
        ),
        pytest.param(
            [NAMED, NAMED],
            lambda first, second: [
                setattr(first, "speaker_status", "inactive"),
                setattr(second, "local_name", BOB),
            ],
            f"{BOB} agreed with {BOB}.",
            id="a-speaker-with-no-line-left-does-not-count",
        ),
    ],
)
async def test_which_name_a_change_leaves_in_the_notes(
    db: Database, before: list[dict[str, Any]], after: Any, expected: str
) -> None:
    recording_id = _meeting(
        db,
        [Speaker(f"SPEAKER_0{i}", fields=fields) for i, fields in enumerate(before)],
    )
    query = (
        select(RecordingSpeaker)
        .where(RecordingSpeaker.recording_id == recording_id)
        .order_by(col(RecordingSpeaker.id))
    )
    with Session(db.engine) as running, Session(db.engine) as editing:
        prompted = shown_names(running.exec(query).all())
        after(*editing.exec(query).all())
        editing.commit()

        changes = names_since_prompt(running, recording_id, prompted)

    assert changes.in_notes(f"{ALICE} agreed with SPEAKER_01.") == expected
