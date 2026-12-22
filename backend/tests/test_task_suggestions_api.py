"""The meeting page's Tasks tab over the API and its worker task (#1336).

Everyone who can open a meeting asks for suggested tasks on their own AI
provider, reads the one shared list without what they dismissed or already
added, and adds suggestions to their own tasks, linked to the meeting.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlmodel import Session, select

import backend.worker.tasks.task_suggestions as task_task
from backend.api.v1.endpoints.transcripts import routes_task_suggestions as routes
from backend.models.recording import Recording, RecordingStatus
from backend.models.recording_share import RecordingShare
from backend.models.speaker import RecordingSpeaker
from backend.models.task import UserTask, UserTaskRecording
from backend.models.task_suggestion import TaskSuggestionChoice, TaskSuggestionList
from backend.models.transcript import Transcript
from backend.tests.sso_sharing_support import build_harness
from backend.utils.context_window import ContextWindowExceededError
from backend.utils.llm_config import ResolvedLLMConfig
from backend.utils.task_suggestions import EARLIER_HEADING, item_key
from backend.utils.time import utc_now

TASK = "backend.worker.tasks.generate_task_suggestions_task"
SEGMENTS = [
    {
        "start": 0.0,
        "end": 6.0,
        "speaker": "SPEAKER_00",
        "text": "I will send the revised budget to finance by Friday.",
    }
]
# 23:30 UTC on Monday 21 December 2026: already Tuesday 22 December in
# Auckland, where the owner is, and still Monday in New York.
RECORDED_AT = datetime(2026, 12, 21, 23, 30)
BUDGET = {
    "title": "Send the revised budget to finance",
    "assignee": "Alice Example",
    "due": "2026-12-25",
    "due_text": "by Friday",
    "detail": "Include the hiring figures.",
}
ROOM = {"title": "Book a room for the review", "assignee": None, "due": None}
MINUTES = {"title": "Chase the minutes", "assignee": "Bob Example", "due": "2019-01-04"}
ANSWER = json.dumps([BUDGET, ROOM, MINUTES])
BUDGET_KEY = item_key("Send the revised budget to finance", "Alice Example")
ROOM_KEY = item_key("Book a room for the review", None)
MINUTES_KEY = item_key("Chase the minutes", "Bob Example")
UNLISTED_KEY = item_key("Pay the invoice", None)


@pytest.fixture
async def harness(tmp_path, monkeypatch):
    """The harness on a file, so the worker task's sync session reaches it too."""
    database = tmp_path / "tasks.db"
    async for built in build_harness(f"sqlite+aiosqlite:///{database}"):
        engine = create_engine(f"sqlite:///{database}")
        monkeypatch.setattr(task_task, "get_sync_session", lambda: Session(engine))
        try:
            yield built
        finally:
            engine.dispose()


@pytest.fixture
def ai(monkeypatch):
    """Every caller has an AI provider unless a test takes it away.

    The installation's own time zone is UTC, for whoever has none of their own.
    """
    monkeypatch.delenv("DEFAULT_TIMEZONE", raising=False)
    state: dict[str, Any] = {"missing": False}

    def config(settings, user_id):
        return ResolvedLLMConfig(
            provider="anthropic",
            api_key=None if state["missing"] else "test-key",
            model=f"model-of-{user_id}",
            api_url=None,
            merged_config=dict(settings or {}),
        )

    async def resolve_async(_db, settings=None, *_args, user_id=None, **_kwargs):
        return config(settings, user_id)

    monkeypatch.setattr(routes, "resolve_llm_config_async", resolve_async)
    monkeypatch.setattr(
        "backend.utils.llm_config.resolve_llm_config",
        lambda _session, settings=None, *_a, user_id=None, **_k: config(
            settings, user_id
        ),
    )
    return state


class FakeLLM:
    def __init__(self, answer: str = ANSWER) -> None:
        self.answer = answer
        self.prompts: list[str] = []

    def generate_text(self, prompt: str, timeout=None, max_tokens=4096) -> str:
        self.prompts.append(prompt)
        return self.answer

    def parts_budget(self, overflow, _refused):
        raise overflow


@pytest.fixture
def llm(monkeypatch) -> FakeLLM:
    fake = FakeLLM()
    monkeypatch.setattr(task_task, "_backend", lambda _config: fake)
    return fake


@pytest.fixture
async def meeting(harness):
    """A processed meeting with a named speaker, shared with an editor and a viewer.

    The owner is in Auckland and the viewer in New York, and the viewer keeps a
    private task of their own linked to the meeting.
    """
    owner = await harness.add_user("owner", settings={"timezone": "Pacific/Auckland"})
    editor = await harness.add_user("editor")
    viewer = await harness.add_user("viewer", settings={"timezone": "America/New_York"})
    recording = await harness.add_recording(owner)
    async with harness.session_maker() as session:
        stored = await session.get(Recording, recording.id)
        stored.created_at = RECORDED_AT
        session.add(stored)
        transcript = (
            await session.execute(
                select(Transcript).where(Transcript.recording_id == recording.id)
            )
        ).scalar_one()
        transcript.segments = SEGMENTS
        transcript.notes = "## Action Items\n- Notes-only action nobody said aloud"
        session.add(transcript)
        session.add(
            RecordingSpeaker(
                recording_id=recording.id,
                diarization_label="SPEAKER_00",
                local_name="Alice Example",
            )
        )
        for user, level in ((editor, "edit"), (viewer, "view")):
            session.add(
                RecordingShare(recording_id=recording.id, user_id=user.id, level=level)
            )
        private = UserTask(title="Private follow-up for my manager", user_id=viewer.id)
        session.add(private)
        await session.flush()
        session.add(UserTaskRecording(task_id=private.id, recording_id=recording.id))
        await session.commit()
    return {"owner": owner, "editor": editor, "viewer": viewer, "recording": recording}


def _path(recording, action: str = "") -> str:
    suffix = f"/{action}" if action else ""
    return f"/api/v1/transcripts/{recording.public_id}/task-suggestions{suffix}"


async def _call(harness, user, recording, action: str = "", **kwargs):
    async with harness.client(user) as client:
        method = "POST" if action else "GET"
        return await client.request(method, _path(recording, action), **kwargs)


def _run_dispatched(dispatched) -> None:
    """Run the last dispatched suggestions task as the worker would."""
    name, args, _ = dispatched[-1]
    assert name == TASK
    task_task.generate_task_suggestions_task(*args)


async def _generated(harness, meeting, dispatched, user="owner") -> None:
    response = await _call(harness, meeting[user], meeting["recording"], "generate")
    assert response.status_code == 200, response.text
    _run_dispatched(dispatched)


async def _keys(harness, user, recording) -> list[str]:
    read = (await _call(harness, user, recording)).json()
    return [item["key"] for item in read["suggestions"]]


async def _tasks_of(harness, user) -> list[UserTask]:
    async with harness.session_maker() as session:
        return list(
            (
                await session.execute(
                    select(UserTask)
                    .where(UserTask.user_id == user.id)
                    .order_by(UserTask.id)
                )
            )
            .scalars()
            .all()
        )


@pytest.mark.anyio
async def test_a_viewer_asks_and_the_list_holds_nothing_of_theirs(
    harness, meeting, ai, llm, stub_celery_dispatch
) -> None:
    """The prompt and the stored list are everyone's: the asker's own tasks,
    time zone and other settings shape neither, and the notes stay out."""
    recording, viewer = meeting["recording"], meeting["viewer"]

    response = await _call(harness, viewer, recording, "generate")

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "generating"
    _, args, _ = stub_celery_dispatch[-1]
    assert args[:2] == [recording.id, viewer.id]
    _run_dispatched(stub_celery_dispatch)

    (prompt,) = llm.prompts
    # The meeting's date in its owner's time zone, not the asker's.
    assert "# Meeting Date\nTuesday 22 December 2026 (2026-12-22)" in prompt
    assert "# Participants\nAlice Example" in prompt
    assert "Alice Example: I will send the revised budget" in prompt
    assert "Private follow-up" not in prompt
    assert "America/New_York" not in prompt
    assert "Notes-only action" not in prompt

    async with harness.session_maker() as session:
        stored = (
            await session.execute(
                select(TaskSuggestionList).where(
                    TaskSuggestionList.recording_id == recording.id
                )
            )
        ).scalar_one()
    assert stored.status == "completed" and stored.run_id is None
    assert stored.requested_by_user_id == viewer.id
    assert [item["key"] for item in stored.suggestions] == [
        BUDGET_KEY,
        ROOM_KEY,
        MINUTES_KEY,
    ]
    # A deadline before the meeting is dropped; the task stays.
    assert [item["due"] for item in stored.suggestions] == ["2026-12-25", None, None]

    owner_read = (await _call(harness, meeting["owner"], recording)).json()
    assert owner_read["total"] == 3
    assert owner_read["suggestions"][0] == {
        "key": BUDGET_KEY,
        "title": "Send the revised budget to finance",
        "detail": "Include the hiring figures.",
        "assignee": "Alice Example",
        "due": "2026-12-25",
        "due_text": "by Friday",
        "body": "Include the hiring figures.\n\nAssigned to Alice Example in the meeting.",
    }
    assert owner_read["suggestions"][1]["assignee"] is None


@pytest.mark.anyio
async def test_choices_are_per_person_and_survive_a_refresh(
    harness, meeting, ai, llm, stub_celery_dispatch
) -> None:
    recording, owner, editor, viewer = (
        meeting["recording"],
        meeting["owner"],
        meeting["editor"],
        meeting["viewer"],
    )
    await _generated(harness, meeting, stub_celery_dispatch, "editor")

    dismissed = await _call(
        harness, viewer, recording, "dismiss", json={"key": ROOM_KEY}
    )
    added = await _call(
        harness, owner, recording, "add", json={"entries": [{"key": BUDGET_KEY}]}
    )

    assert dismissed.status_code == 200, dismissed.text
    assert [item["key"] for item in dismissed.json()["suggestions"]] == [
        BUDGET_KEY,
        MINUTES_KEY,
    ]
    assert added.status_code == 200, added.text
    assert [item["key"] for item in added.json()["state"]["suggestions"]] == [
        ROOM_KEY,
        MINUTES_KEY,
    ]
    assert await _keys(harness, editor, recording) == [
        BUDGET_KEY,
        ROOM_KEY,
        MINUTES_KEY,
    ]

    # A refresh that words one the same way, with other spacing and case.
    llm.answer = json.dumps(
        [{**BUDGET, "title": "send the revised  budget to finance."}, ROOM, MINUTES]
    )
    await _generated(harness, meeting, stub_celery_dispatch, "viewer")
    assert await _keys(harness, viewer, recording) == [BUDGET_KEY, MINUTES_KEY]
    assert await _keys(harness, owner, recording) == [ROOM_KEY, MINUTES_KEY]
    after = (await _call(harness, owner, recording)).json()
    assert after["total"] == 3


@pytest.mark.anyio
async def test_the_same_task_for_two_people_is_chosen_one_at_a_time(
    harness, meeting, ai, llm, stub_celery_dispatch
) -> None:
    recording, viewer = meeting["recording"], meeting["viewer"]
    llm.answer = json.dumps(
        [
            {"title": "Send the Q3 deck", "assignee": "Alice Example"},
            {"title": "Send the Q3 deck", "assignee": "Bob Example"},
        ]
    )
    await _generated(harness, meeting, stub_celery_dispatch)
    alice, bob = await _keys(harness, viewer, recording)

    dismissed = await _call(harness, viewer, recording, "dismiss", json={"key": alice})

    assert [
        (item["title"], item["assignee"]) for item in dismissed.json()["suggestions"]
    ] == [("Send the Q3 deck", "Bob Example")]
    added = await _call(
        harness, viewer, recording, "add", json={"entries": [{"key": bob}]}
    )
    assert [item["key"] for item in added.json()["added"]] == [bob]
    *_, task = await _tasks_of(harness, viewer)
    assert task.body == "Assigned to Bob Example in the meeting."


def _earlier_in(prompt: str) -> list[dict[str, Any]]:
    """The list a prompt gives the model as the one its answer replaces."""
    block = prompt.split(f"{EARLIER_HEADING}\n")[1].split("\n\n# Transcript")[0]
    return json.loads(block[block.index("[\n") :])


@pytest.mark.anyio
async def test_a_refresh_repeats_the_shared_list_and_nobodys_choices(
    harness, meeting, ai, llm, stub_celery_dispatch
) -> None:
    """The list being replaced goes to the model, so it repeats an action in the
    words someone chose it by. Who dismissed or added what never does."""
    recording, viewer = meeting["recording"], meeting["viewer"]
    await _generated(harness, meeting, stub_celery_dispatch)
    await _generated(harness, meeting, stub_celery_dispatch)
    await _call(harness, viewer, recording, "dismiss", json={"key": MINUTES_KEY})
    await _call(
        harness, viewer, recording, "add", json={"entries": [{"key": ROOM_KEY}]}
    )

    await _generated(harness, meeting, stub_celery_dispatch)

    def rewording(prompt, timeout=None, max_tokens=4096):
        """A model that words the room afresh unless the prompt gives its title."""
        llm.prompts.append(prompt)
        titles = [item["title"] for item in _earlier_in(prompt)]
        room = "Reserve a room for the review"
        return json.dumps(
            [
                {"title": ROOM["title"] if ROOM["title"] in titles else room},
                {"title": "Draft the minutes", "assignee": "Bob Example"},
            ]
        )

    llm.generate_text = rewording
    await _generated(harness, meeting, stub_celery_dispatch, "viewer")

    first, before, after, by_viewer = llm.prompts
    assert EARLIER_HEADING not in first
    assert _earlier_in(before) == [
        {"title": BUDGET["title"], "assignee": "Alice Example"},
        {"title": ROOM["title"], "assignee": None},
        {"title": MINUTES["title"], "assignee": "Bob Example"},
    ]
    # The same prompt whatever anyone chose since, and whoever asks.
    assert after == before
    assert by_viewer == before
    # The room keeps its title, so it stays hidden from the viewer who added it.
    read = (await _call(harness, viewer, recording)).json()
    assert [item["title"] for item in read["suggestions"]] == ["Draft the minutes"]
    owner_read = (await _call(harness, meeting["owner"], recording)).json()
    assert [item["title"] for item in owner_read["suggestions"]] == [
        "Book a room for the review",
        "Draft the minutes",
    ]


@pytest.mark.anyio
async def test_a_refresh_with_no_room_for_the_earlier_list_goes_without_it(
    harness, meeting, ai, llm, stub_celery_dispatch
) -> None:
    """A window that held the first run's prompt may not hold the list as well."""
    await _generated(harness, meeting, stub_celery_dispatch)

    def small_window(prompt, timeout=None, max_tokens=4096):
        llm.prompts.append(prompt)
        if EARLIER_HEADING in prompt:
            raise ContextWindowExceededError("refused")
        return json.dumps([ROOM])

    llm.generate_text = small_window
    await _generated(harness, meeting, stub_celery_dispatch)

    read = (await _call(harness, meeting["owner"], meeting["recording"])).json()
    assert read["status"] == "completed"
    assert [item["key"] for item in read["suggestions"]] == [ROOM_KEY]
    assert [EARLIER_HEADING in prompt for prompt in llm.prompts] == [False, True, False]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("action", "body"),
    [
        ("dismiss", {"key": UNLISTED_KEY}),
        ("add", {"entries": [{"key": BUDGET_KEY}, {"key": UNLISTED_KEY}]}),
    ],
)
async def test_only_a_suggestion_the_list_holds_can_be_dismissed_or_added(  # noqa: PLR0913 - fixtures and cases are parameters
    harness, meeting, ai, llm, stub_celery_dispatch, action, body
) -> None:
    recording, viewer = meeting["recording"], meeting["viewer"]
    before = await _call(harness, viewer, recording, action, json=body)
    await _generated(harness, meeting, stub_celery_dispatch)

    refused = await _call(harness, viewer, recording, action, json=body)

    assert before.status_code == refused.status_code == 409
    assert refused.json()["detail"] == routes.NOT_SUGGESTED_DETAIL
    async with harness.session_maker() as session:
        choices = (await session.execute(select(TaskSuggestionChoice))).all()
    assert choices == []
    assert [task.title for task in await _tasks_of(harness, viewer)] == [
        "Private follow-up for my manager"
    ]


@pytest.mark.anyio
async def test_a_viewer_adds_a_task_of_their_own_linked_to_the_shared_meeting(
    harness, meeting, ai, llm, stub_celery_dispatch
) -> None:
    recording, viewer = meeting["recording"], meeting["viewer"]
    await _generated(harness, meeting, stub_celery_dispatch)

    response = await _call(
        harness, viewer, recording, "add", json={"entries": [{"key": BUDGET_KEY}]}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    (added,) = body["added"]
    assert (added["key"], added["title"]) == (BUDGET_KEY, BUDGET["title"])
    assert body["already"] == []
    *_, task = await _tasks_of(harness, viewer)
    assert task.id == added["task_id"]
    assert task.title == "Send the revised budget to finance"
    assert task.body == (
        "Include the hiring figures.\n\nAssigned to Alice Example in the meeting."
    )
    # Friday 25 December at 17:00 in New York, the viewer's time zone.
    assert task.due_at == datetime(2026, 12, 25, 22, 0)
    assert await _tasks_of(harness, meeting["owner"]) == []

    # The Tasks page lists it with the meeting, which the viewer can open.
    async with harness.client(viewer) as client:
        listed = await client.get(
            "/api/v1/tasks/",
            params={"status": "all", "recording_id": recording.public_id},
        )
    assert listed.status_code == 200, listed.text
    (read,) = [item for item in listed.json() if item["id"] == task.id]
    assert read["tags"] == []
    assert [(link["id"], link["can_open"]) for link in read["linked_recordings"]] == [
        (recording.public_id, True)
    ]


@pytest.mark.anyio
async def test_an_edited_suggestion_is_added_as_edited(
    harness, meeting, ai, llm, stub_celery_dispatch
) -> None:
    recording, editor = meeting["recording"], meeting["editor"]
    await _generated(harness, meeting, stub_celery_dispatch)

    response = await _call(
        harness,
        editor,
        recording,
        "add",
        json={
            "entries": [
                {
                    "key": BUDGET_KEY,
                    "title": "  Send   the budget  ",
                    "body": "Line one\r\nLine two",
                    "due": None,
                },
                {"key": ROOM_KEY, "due": "2027-01-08"},
            ]
        },
    )

    assert response.status_code == 200, response.text
    budget, room = await _tasks_of(harness, editor)
    assert (budget.title, budget.body, budget.due_at) == (
        "Send the budget",
        "Line one\nLine two",
        None,
    )
    # The editor has no time zone of their own: the installation's, UTC here.
    assert (room.title, room.due_at) == (
        "Book a room for the review",
        datetime(2027, 1, 8, 17, 0),
    )
    assert room.body == "Not assigned to anyone in the meeting."
    assert await _keys(harness, editor, recording) == [MINUTES_KEY]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("entry", "detail"),
    [
        ({"title": "Send\nthe budget"}, "Keep the task's title on one line."),
        ({"title": "Send\u2028the budget"}, "Keep the task's title on one line."),
        ({"title": ""}, "Give the task a title."),
        ({"body": "Ring \x07"}, "A task's body cannot contain control characters."),
        # Neither end of the calendar has a UTC moment in every time zone.
        ({"due": "9999-12-31"}, "Choose a deadline between 2000 and 2099."),
        ({"due": "0001-01-01"}, "Choose a deadline between 2000 and 2099."),
    ],
)
async def test_an_edit_a_task_cannot_take_adds_nothing(  # noqa: PLR0913 - fixtures and cases are parameters
    harness, meeting, ai, llm, stub_celery_dispatch, entry, detail
) -> None:
    recording, viewer = meeting["recording"], meeting["viewer"]
    await _generated(harness, meeting, stub_celery_dispatch)

    response = await _call(
        harness,
        viewer,
        recording,
        "add",
        json={"entries": [{"key": ROOM_KEY}, {"key": BUDGET_KEY, **entry}]},
    )

    assert response.status_code == 422
    assert response.json()["detail"] == detail
    assert len(await _tasks_of(harness, viewer)) == 1
    assert await _keys(harness, viewer, recording) == [
        BUDGET_KEY,
        ROOM_KEY,
        MINUTES_KEY,
    ]


@pytest.mark.anyio
async def test_adding_a_suggestion_again_creates_no_second_task(
    harness, meeting, ai, llm, stub_celery_dispatch
) -> None:
    """A double click, the same key twice in one request, or Add all after an
    Add: each suggestion becomes one task for each person."""
    recording, viewer = meeting["recording"], meeting["viewer"]
    await _generated(harness, meeting, stub_celery_dispatch)

    first = await _call(
        harness,
        viewer,
        recording,
        "add",
        json={"entries": [{"key": BUDGET_KEY}, {"key": BUDGET_KEY}]},
    )
    again = await _call(
        harness, viewer, recording, "add", json={"entries": [{"key": BUDGET_KEY}]}
    )
    await _call(harness, viewer, recording, "dismiss", json={"key": MINUTES_KEY})
    add_all = await _call(
        harness,
        viewer,
        recording,
        "add",
        json={
            "entries": [{"key": BUDGET_KEY}, {"key": ROOM_KEY}, {"key": MINUTES_KEY}]
        },
    )

    assert [item["key"] for item in first.json()["added"]] == [BUDGET_KEY]
    assert again.json()["added"] == []
    assert again.json()["already"] == [BUDGET_KEY]
    assert [item["key"] for item in add_all.json()["added"]] == [ROOM_KEY]
    assert add_all.json()["already"] == [BUDGET_KEY, MINUTES_KEY]
    titles = [task.title for task in await _tasks_of(harness, viewer)]
    assert titles == [
        "Private follow-up for my manager",
        "Send the revised budget to finance",
        "Book a room for the review",
    ]
    assert add_all.json()["state"]["suggestions"] == []
    # Dismissing what was added leaves it added.
    await _call(harness, viewer, recording, "dismiss", json={"key": BUDGET_KEY})
    async with harness.session_maker() as session:
        choices = dict(
            (
                await session.execute(
                    select(TaskSuggestionChoice.item_key, TaskSuggestionChoice.choice)
                )
            ).all()
        )
    assert choices == {BUDGET_KEY: "added", ROOM_KEY: "added", MINUTES_KEY: "dismissed"}


@pytest.mark.anyio
async def test_choices_are_inserted_in_key_order_and_tasks_in_the_order_asked(
    harness, meeting, ai, llm, stub_celery_dispatch
) -> None:
    recording, viewer = meeting["recording"], meeting["viewer"]
    await _generated(harness, meeting, stub_celery_dispatch)
    asked = sorted([BUDGET_KEY, ROOM_KEY, MINUTES_KEY], reverse=True)

    response = await _call(
        harness,
        viewer,
        recording,
        "add",
        json={"entries": [{"key": key} for key in asked]},
    )

    assert [item["key"] for item in response.json()["added"]] == asked
    async with harness.session_maker() as session:
        inserted = (
            (
                await session.execute(
                    select(TaskSuggestionChoice.item_key).order_by(
                        TaskSuggestionChoice.id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert inserted == sorted(asked)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("installation", "held_on", "due_at"),
    [
        # 23:30 UTC on Monday is Monday in UTC and Tuesday in Tokyo.
        (None, "Monday 21 December 2026", datetime(2026, 12, 25, 17, 0)),
        ("Asia/Tokyo", "Tuesday 22 December 2026", datetime(2026, 12, 25, 8, 0)),
    ],
)
async def test_people_with_no_time_zone_get_the_installations(  # noqa: PLR0913 - fixtures and cases are parameters
    harness,
    ai,
    llm,
    stub_celery_dispatch,
    monkeypatch,
    installation,
    held_on,
    due_at,
) -> None:
    """The meeting's date from its owner and the deadline from whoever adds the
    task, neither of whom has set a time zone."""
    if installation:
        monkeypatch.setenv("DEFAULT_TIMEZONE", installation)
    owner = await harness.add_user("owner")
    recording = await harness.add_recording(owner)
    async with harness.session_maker() as session:
        (await session.get(Recording, recording.id)).created_at = RECORDED_AT
        transcript = (
            await session.execute(
                select(Transcript).where(Transcript.recording_id == recording.id)
            )
        ).scalar_one()
        transcript.segments = SEGMENTS
        await session.commit()
    await _generated(
        harness, {"owner": owner, "recording": recording}, stub_celery_dispatch
    )

    response = await _call(
        harness, owner, recording, "add", json={"entries": [{"key": BUDGET_KEY}]}
    )

    assert response.status_code == 200, response.text
    assert f"# Meeting Date\n{held_on} (" in llm.prompts[0]
    (task,) = await _tasks_of(harness, owner)
    assert task.due_at == due_at


@pytest.mark.anyio
async def test_one_run_at_a_time_and_only_on_a_processed_meeting(
    harness, meeting, ai, llm, stub_celery_dispatch
) -> None:
    recording, owner, viewer = (
        meeting["recording"],
        meeting["owner"],
        meeting["viewer"],
    )

    assert (await _call(harness, owner, recording, "generate")).status_code == 200
    second = await _call(harness, viewer, recording, "generate")
    assert second.status_code == 409
    assert second.json()["detail"] == routes.ALREADY_GENERATING_DETAIL
    assert len(stub_celery_dispatch) == 1

    async with harness.session_maker() as session:
        stored = await session.get(Recording, recording.id)
        stored.status = RecordingStatus.PROCESSING
        session.add(stored)
        await session.commit()
    refused = await _call(harness, viewer, recording, "generate")
    assert refused.status_code == 409
    assert refused.json()["detail"] == routes.NOT_PROCESSED_DETAIL
    assert (await _call(harness, viewer, recording)).json()["available"] is False


@pytest.mark.anyio
async def test_a_caller_without_an_ai_provider_is_told_and_nothing_is_claimed(
    harness, meeting, ai, stub_celery_dispatch
) -> None:
    ai["missing"] = True

    response = await _call(harness, meeting["viewer"], meeting["recording"], "generate")

    assert response.status_code == 400
    assert response.json()["detail"] == (
        "No API key configured for anthropic. "
        "Configure an AI provider and model in Settings."
    )
    assert stub_celery_dispatch == []


@pytest.mark.anyio
async def test_a_failed_run_keeps_the_list_and_only_editors_read_why(
    harness, meeting, ai, llm, stub_celery_dispatch
) -> None:
    """As for the notes: the owner and editors read the stored reason, and
    someone who can only view reads that it failed, even of their own run."""
    recording, viewer = meeting["recording"], meeting["viewer"]
    await _generated(harness, meeting, stub_celery_dispatch)

    llm.answer = "I could not find any tasks, sorry."
    await _generated(harness, meeting, stub_celery_dispatch, "viewer")

    reads = {
        role: (await _call(harness, meeting[role], recording)).json()
        for role in ("owner", "editor", "viewer")
    }
    assert {role: read["status"] for role, read in reads.items()} == dict.fromkeys(
        reads, "error"
    )
    assert reads["owner"]["error_message"] == task_task.UNREADABLE_ANSWER_MESSAGE
    assert reads["editor"]["error_message"] == task_task.UNREADABLE_ANSWER_MESSAGE
    assert reads["viewer"]["error_message"] == routes.FAILED_LINE
    assert [item["key"] for item in reads["viewer"]["suggestions"]] == [
        BUDGET_KEY,
        ROOM_KEY,
        MINUTES_KEY,
    ]

    # A provider's own error is stored as it came, and only editors read it.
    def refuse(prompt, timeout=None, max_tokens=4096):
        raise RuntimeError("anthropic: credit balance too low for account 42")

    llm.generate_text = refuse
    await _generated(harness, meeting, stub_celery_dispatch, "viewer")
    owner_read = (await _call(harness, meeting["owner"], recording)).json()
    viewer_read = (await _call(harness, viewer, recording)).json()
    assert "credit balance" in owner_read["error_message"]
    assert viewer_read["error_message"] == routes.FAILED_LINE


@pytest.mark.anyio
async def test_a_run_that_lost_its_claim_publishes_nothing(
    harness, meeting, ai, llm, stub_celery_dispatch
) -> None:
    recording = meeting["recording"]
    await _call(harness, meeting["owner"], recording, "generate")
    async with harness.session_maker() as session:
        stored = (
            await session.execute(
                select(TaskSuggestionList).where(
                    TaskSuggestionList.recording_id == recording.id
                )
            )
        ).scalar_one()
        stored.updated_at = utc_now() - timedelta(minutes=20)
        session.add(stored)
        await session.commit()
    assert (await _call(harness, meeting["owner"], recording)).json()[
        "status"
    ] == "error"
    await _call(harness, meeting["viewer"], recording, "generate")

    _, lost_args, _ = stub_celery_dispatch[0]
    task_task.generate_task_suggestions_task(*lost_args)

    assert llm.prompts == []


@pytest.mark.anyio
async def test_a_run_that_loses_its_claim_while_it_works_says_it_stored_nothing(  # noqa: PLR0913 - fixtures are parameters
    harness, meeting, ai, llm, stub_celery_dispatch, caplog
) -> None:
    """Another run took the list while this one waited on the model."""
    recording = meeting["recording"]
    await _call(harness, meeting["owner"], recording, "generate")

    def taken_over(prompt, timeout=None, max_tokens=4096):
        with task_task.get_sync_session() as session:
            stored = session.exec(select(TaskSuggestionList)).one()
            stored.run_id = uuid4()
            session.add(stored)
            session.commit()
        return ANSWER

    llm.generate_text = taken_over
    with caplog.at_level(logging.INFO, logger="backend.worker.tasks.suggestion_runs"):
        _, args, _ = stub_celery_dispatch[-1]
        result = task_task.generate_task_suggestions_task(*args)

    assert result == {"status": "skipped", "reason": "claim_not_owned"}
    logged = [record.getMessage() for record in caplog.records]
    assert not any(line.startswith("Stored") for line in logged)
    assert any(line.startswith("Discarded task suggestions") for line in logged)
    read = (await _call(harness, meeting["owner"], recording)).json()
    assert read["status"] == "generating" and read["total"] == 0


@pytest.mark.anyio
async def test_a_meeting_too_long_for_a_window_the_backend_cannot_measure_fails_plainly(
    harness, meeting, ai, llm, stub_celery_dispatch
) -> None:
    def refuse(prompt, timeout=None, max_tokens=4096):
        raise ContextWindowExceededError("refused")

    llm.generate_text = refuse
    await _generated(harness, meeting, stub_celery_dispatch, "viewer")

    read = (await _call(harness, meeting["owner"], meeting["recording"])).json()
    assert read["error_message"] == task_task.TOO_LONG_MESSAGE


@pytest.mark.anyio
async def test_deleting_the_meeting_removes_its_suggestions_and_choices(
    harness, meeting, ai, llm, stub_celery_dispatch
) -> None:
    recording, viewer = meeting["recording"], meeting["viewer"]
    await _generated(harness, meeting, stub_celery_dispatch)
    await _call(harness, viewer, recording, "dismiss", json={"key": ROOM_KEY})
    await _call(
        harness, viewer, recording, "add", json={"entries": [{"key": BUDGET_KEY}]}
    )

    async with harness.session_maker() as session:
        await session.delete(await session.get(Recording, recording.id))
        await session.commit()
        lists = (await session.execute(select(TaskSuggestionList))).all()
        choices = (await session.execute(select(TaskSuggestionChoice))).all()
    assert lists == [] and choices == []
    # The task the viewer added is theirs and stays.
    assert "Send the revised budget to finance" in [
        task.title for task in await _tasks_of(harness, viewer)
    ]
