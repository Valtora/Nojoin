"""A rename or merge made while the notes are being written reaches them (#1318).

The prompt names each speaker as they were when it was built, and a model takes
minutes to answer. The change is made here from inside the model call, through
the same HTTP routes as the app, for both ways notes are written: Regenerate
Notes and the automatic stage.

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
from sqlmodel import Session, col, select

import backend.worker.tasks as tasks_module
from backend.models.recording import Recording
from backend.models.speaker import RecordingSpeaker
from backend.models.timeline_note import TimelineNote
from backend.models.transcript import Transcript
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
from backend.utils.canonical_pipeline.notes_propagation import names_since_prompt
from backend.utils.generation_claim import NOTES_RUN
from backend.utils.generation_run import acquire_run
from backend.utils.meeting_intelligence import AutomaticMeetingIntelligenceResult
from backend.utils.notes_speaker_labels import shown_names

# Generated notes are indexed for search, which embeds them (#689).
pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("stub_text_embedding")]

ALICE, BOB, CAROL = "Alice Example", "Bob Example", "Carol Example"
USER_NOTE = f"Ask {ALICE} and {BOB} for the figures"
BODY = f"## Summary\n\n{ALICE} opened and {BOB} agreed."

SETTINGS = {"llm_provider": "anthropic", "anthropic_model": "claude-test"}

Change = Callable[[], Awaitable[Any]]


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


@dataclass(frozen=True)
class Run:
    """How the notes are written, and what the model answers."""

    automatic: bool
    body: str = BODY
    mapping: dict[str, str] = field(default_factory=dict)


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

    monkeypatch.setattr(
        "backend.processing.llm_backends.factory.get_llm_backend",
        lambda *args, **kwargs: FakeLLM(),
    )
    monkeypatch.setattr(tasks_module.config_manager, "get_all", lambda: SETTINGS)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-valid")
    monkeypatch.setattr(tasks_module, "get_sync_session", lambda: Session(db.engine))
    task: Any = (
        tasks_module.generate_meeting_intelligence_task
        if run.automatic
        else tasks_module.generate_notes_task
    )
    task._session = None
    try:
        await asyncio.to_thread(task.run, recording_id, notes_run_id=token)
    finally:
        if task._session is not None:
            task._session.close()
        task._session = None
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
