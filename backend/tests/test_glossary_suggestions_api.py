"""The meeting page's Glossary tab over the API and its worker task (#795).

Everyone who can open a meeting asks for suggestions on their own AI settings,
reads the one shared list without what their own glossary, the shared glossary
and their own dismissals cover, and adds lines to their own glossary through
one server-side write.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest
from fastapi import Depends, Request
from sqlalchemy import create_engine
from sqlmodel import Session, select

import backend.worker.tasks.glossary_suggestions as glossary_task
from backend.api import deps
from backend.api.v1.endpoints.transcripts import routes_glossary_suggestions as routes
from backend.models.glossary_suggestion import (
    GlossarySuggestionDismissal,
    GlossarySuggestionList,
)
from backend.models.recording import Recording, RecordingStatus
from backend.models.recording_share import RecordingShare
from backend.models.speaker import RecordingSpeaker
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.tests.sso_sharing_support import build_harness
from backend.utils.context_window import ContextWindowExceededError
from backend.utils.llm_config import ResolvedLLMConfig
from backend.utils.time import utc_now

TASK = "backend.worker.tasks.generate_glossary_suggestions_task"
SEGMENTS = [
    {
        "start": 0.0,
        "end": 6.0,
        "speaker": "SPEAKER_00",
        "text": "The Larkspur ARR figures moved to the cubanetties cluster.",
    }
]
ANSWER = json.dumps(
    [
        {"term": "ARR", "kind": "acronym", "meaning": "annual recurring revenue"},
        {"term": "Larkspur", "kind": "project", "meaning": "the reporting project"},
        {
            "term": "Kubernetes",
            "kind": "product",
            "meaning": "container platform",
            "heard_as": "cubanetties",
        },
        {"term": "Alice Example", "kind": "jargon", "meaning": "the speaker"},
        {"term": "Carol", "kind": "person", "meaning": "someone mentioned"},
    ]
)
SHARED = "ARR: annual recurring revenue"


@pytest.fixture
async def harness(tmp_path, monkeypatch):
    """The harness on a file, so the worker task's sync session reaches it too."""
    database = tmp_path / "glossary.db"
    async for built in build_harness(f"sqlite+aiosqlite:///{database}"):
        engine = create_engine(f"sqlite:///{database}")
        monkeypatch.setattr(glossary_task, "get_sync_session", lambda: Session(engine))
        try:
            yield built
        finally:
            engine.dispose()


@pytest.fixture
def ai(monkeypatch):
    """Every caller has an AI provider unless a test takes it away."""
    state: dict[str, Any] = {"missing": False}

    def config(settings, user_id):
        merged = {
            "install_glossary_terms": SHARED,
            "glossary_terms": (settings or {}).get("glossary_terms", ""),
        }
        return ResolvedLLMConfig(
            provider="anthropic",
            api_key=None if state["missing"] else "test-key",
            model=f"model-of-{user_id}",
            api_url=None,
            merged_config=merged,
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
    monkeypatch.setattr(routes, "_shared_glossary", lambda: SHARED)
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
    monkeypatch.setattr(glossary_task, "_backend", lambda _config: fake)
    return fake


@pytest.fixture
async def meeting(harness):
    """A processed meeting with a named speaker, shared with an editor and a viewer."""
    owner = await harness.add_user("owner")
    editor = await harness.add_user("editor")
    viewer = await harness.add_user("viewer")
    recording = await harness.add_recording(owner)
    async with harness.session_maker() as session:
        transcript = (
            await session.execute(
                select(Transcript).where(Transcript.recording_id == recording.id)
            )
        ).scalar_one()
        transcript.segments = SEGMENTS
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
        await session.commit()
    return {"owner": owner, "editor": editor, "viewer": viewer, "recording": recording}


def _path(recording, action: str = "") -> str:
    suffix = f"/{action}" if action else ""
    return f"/api/v1/transcripts/{recording.public_id}/glossary-suggestions{suffix}"


async def _call(harness, user, recording, action: str = "", **kwargs):
    async with harness.client(user) as client:
        method = "POST" if action else "GET"
        return await client.request(method, _path(recording, action), **kwargs)


def _run_dispatched(dispatched) -> None:
    """Run the last dispatched suggestions task as the worker would."""
    name, args, _ = dispatched[-1]
    assert name == TASK
    glossary_task.generate_glossary_suggestions_task(*args)


async def _set_glossary(harness, user: User, glossary: str) -> None:
    async with harness.session_maker() as session:
        stored = await session.get(User, user.id)
        stored.settings = {**(stored.settings or {}), "glossary_terms": glossary}
        session.add(stored)
        await session.commit()


async def _stored_list(harness, recording) -> GlossarySuggestionList | None:
    async with harness.session_maker() as session:
        return (
            await session.execute(
                select(GlossarySuggestionList).where(
                    GlossarySuggestionList.recording_id == recording.id
                )
            )
        ).scalar_one_or_none()


@pytest.mark.anyio
async def test_a_viewer_asks_and_the_list_keeps_nothing_of_their_glossary(
    harness, meeting, ai, llm, stub_celery_dispatch
) -> None:
    """A's private entry stays A's: B still gets the term, and A's meaning
    reaches neither the model nor the list everyone reads."""
    recording, viewer, owner = meeting["recording"], meeting["viewer"], meeting["owner"]
    await _set_glossary(harness, viewer, "Larkspur: our private codename for it")

    response = await _call(harness, viewer, recording, "generate")

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "generating"
    name, args, _ = stub_celery_dispatch[-1]
    assert args[:2] == [recording.id, viewer.id]
    _run_dispatched(stub_celery_dispatch)

    # The prompt held the shared glossary, the meeting's people and the
    # transcript, and nothing of the viewer's own glossary.
    (prompt,) = llm.prompts
    assert f"# Shared Glossary\n{SHARED}" in prompt
    assert "private codename" not in prompt
    assert "# Participants\nAlice Example" in prompt
    assert "Alice Example: The Larkspur ARR figures" in prompt
    # Stored: not the shared term, never a person, and the viewer's term kept
    # with the model's meaning.
    stored = await _stored_list(harness, recording)
    assert [item["term"] for item in stored.suggestions] == ["Larkspur", "Kubernetes"]
    assert "private codename" not in json.dumps(stored.suggestions)
    assert stored.status == "completed" and stored.run_id is None

    owner_read = (await _call(harness, owner, recording)).json()
    assert owner_read["status"] == "completed"
    assert [item["line"] for item in owner_read["suggestions"]] == [
        "Larkspur: the reporting project",
        'Kubernetes: container platform; heard as "cubanetties"',
    ]
    viewer_read = (await _call(harness, viewer, recording)).json()
    assert [item["term"] for item in viewer_read["suggestions"]] == ["Kubernetes"]


@pytest.mark.anyio
async def test_dismissals_are_per_person_and_survive_a_refresh(
    harness, meeting, ai, llm, stub_celery_dispatch
) -> None:
    recording, editor, viewer = (
        meeting["recording"],
        meeting["editor"],
        meeting["viewer"],
    )
    llm.answer = json.dumps(
        [
            {"term": "Larkspur", "kind": "project", "meaning": "the project"},
            {"term": "SLO", "kind": "acronym", "meaning": "service level objective"},
        ]
    )
    await _call(harness, editor, recording, "generate")
    _run_dispatched(stub_celery_dispatch)

    dismissed = await _call(
        harness, viewer, recording, "dismiss", json={"term": " larkspur "}
    )

    assert dismissed.status_code == 200, dismissed.text
    assert [item["term"] for item in dismissed.json()["suggestions"]] == ["SLO"]
    editor_read = (await _call(harness, editor, recording)).json()
    assert [item["term"] for item in editor_read["suggestions"]] == ["Larkspur", "SLO"]

    await _call(harness, editor, recording, "generate")
    _run_dispatched(stub_celery_dispatch)
    after_refresh = (await _call(harness, viewer, recording)).json()
    assert [item["term"] for item in after_refresh["suggestions"]] == ["SLO"]
    assert after_refresh["total"] == 2


@pytest.mark.anyio
async def test_only_a_term_the_list_holds_can_be_dismissed(
    harness, meeting, ai, llm, stub_celery_dispatch
) -> None:
    recording, viewer = meeting["recording"], meeting["viewer"]
    before = await _call(
        harness, viewer, recording, "dismiss", json={"term": "Larkspur"}
    )
    await _call(harness, viewer, recording, "generate")
    _run_dispatched(stub_celery_dispatch)

    # ARR was suggested but is in the shared glossary, so the list never held it.
    refused = await _call(harness, viewer, recording, "dismiss", json={"term": "ARR"})

    assert before.status_code == refused.status_code == 409
    assert refused.json()["detail"] == routes.NOT_SUGGESTED_DETAIL
    async with harness.session_maker() as session:
        rows = (await session.execute(select(GlossarySuggestionDismissal))).all()
    assert rows == []


@pytest.mark.anyio
async def test_add_writes_the_callers_glossary_on_the_server(
    harness, meeting, ai, llm, stub_celery_dispatch
) -> None:
    recording, viewer = meeting["recording"], meeting["viewer"]
    llm.answer = json.dumps(
        [
            {"term": "Larkspur", "kind": "project", "meaning": "the project"},
            {"term": "SLO", "kind": "acronym", "meaning": "service level objective"},
            {"term": "Kubernetes", "kind": "product", "heard_as": "cubanetties"},
        ]
    )
    await _call(harness, viewer, recording, "generate")
    _run_dispatched(stub_celery_dispatch)
    await _set_glossary(harness, viewer, "SLO: our own definition")

    response = await _call(
        harness,
        viewer,
        recording,
        "add",
        json={
            "entries": [
                # Edited before adding, its term renamed.
                {"line": "Project Larkspur: reporting", "term": "Larkspur"},
                {"line": "SLO: service level objective", "term": "SLO"},
            ]
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["added"] == ["Project Larkspur: reporting"]
    assert body["already"] == ["SLO: service level objective"]
    assert [item["term"] for item in body["state"]["suggestions"]] == ["Kubernetes"]
    async with harness.session_maker() as session:
        stored = await session.get(User, viewer.id)
        owner = await session.get(User, meeting["owner"].id)
    assert stored.settings["glossary_terms"] == (
        "SLO: our own definition\nProject Larkspur: reporting"
    )
    assert "glossary_terms" not in (owner.settings or {})

    everything = await _call(
        harness,
        viewer,
        recording,
        "add",
        json={"entries": [{"line": 'Kubernetes: heard as "cubanetties"'}]},
    )
    assert everything.json()["state"]["suggestions"] == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("line", "detail"),
    [
        ("no separator", "Write the entry as Term: meaning."),
        ("Big: " + "x" * 400, "8,000-character limit"),
    ],
)
async def test_add_refuses_a_line_that_would_not_be_a_valid_glossary(
    harness, meeting, ai, line: str, detail: str
) -> None:
    viewer = meeting["viewer"]
    await _set_glossary(harness, viewer, "A: " + "x" * 7700)

    response = await _call(
        harness, viewer, meeting["recording"], "add", json={"entries": [{"line": line}]}
    )

    assert response.status_code == 422
    assert detail in response.json()["detail"]
    async with harness.session_maker() as session:
        stored = await session.get(User, viewer.id)
    assert stored.settings["glossary_terms"] == "A: " + "x" * 7700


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
    assert await _stored_list(harness, meeting["recording"]) is None


@pytest.mark.anyio
async def test_a_failed_run_keeps_the_list_and_only_editors_read_why(
    harness, meeting, ai, llm, stub_celery_dispatch
) -> None:
    """As for the notes: the owner and editors read the stored reason, and
    someone who can only view reads that it failed, even of their own run."""
    recording, viewer = meeting["recording"], meeting["viewer"]
    await _call(harness, meeting["owner"], recording, "generate")
    _run_dispatched(stub_celery_dispatch)

    llm.answer = "I could not find any terms, sorry."
    await _call(harness, viewer, recording, "generate")
    _run_dispatched(stub_celery_dispatch)

    reads = {
        role: (await _call(harness, meeting[role], recording)).json()
        for role in ("owner", "editor", "viewer")
    }
    assert {role: read["status"] for role, read in reads.items()} == dict.fromkeys(
        reads, "error"
    )
    assert reads["owner"]["error_message"] == glossary_task.UNREADABLE_ANSWER_MESSAGE
    assert reads["editor"]["error_message"] == glossary_task.UNREADABLE_ANSWER_MESSAGE
    assert reads["viewer"]["error_message"] == routes.FAILED_LINE
    assert [item["term"] for item in reads["viewer"]["suggestions"]] == [
        "Larkspur",
        "Kubernetes",
    ]


@pytest.mark.anyio
async def test_a_settings_save_keeps_an_add_made_after_it_read_the_user(
    harness, meeting, ai, stub_celery_dispatch
) -> None:
    """The save reads the row afresh under its lock, so a glossary line added
    after the request loaded the user is not written over."""
    viewer = meeting["viewer"]
    await _set_glossary(harness, viewer, "")

    async def user_then_add(
        request: Request,
        db=Depends(deps.get_db),
        token=Depends(deps.reusable_oauth2),
    ):
        user = await deps.get_current_user(request, db, token)
        await _set_glossary(harness, viewer, "SLO: service level objective")
        return user

    harness.app.dependency_overrides[deps.get_current_user] = user_then_add
    try:
        async with harness.client(viewer) as client:
            response = await client.post("/api/v1/settings", json={"theme": "dark"})
    finally:
        harness.app.dependency_overrides.pop(deps.get_current_user)

    assert response.status_code == 200, response.text
    async with harness.session_maker() as session:
        stored = await session.get(User, viewer.id)
    assert stored.settings["glossary_terms"] == "SLO: service level objective"
    assert stored.settings["theme"] == "dark"


@pytest.mark.anyio
async def test_a_run_that_lost_its_claim_publishes_nothing(
    harness, meeting, ai, llm, stub_celery_dispatch
) -> None:
    recording = meeting["recording"]
    await _call(harness, meeting["owner"], recording, "generate")
    async with harness.session_maker() as session:
        stored = (
            await session.execute(
                select(GlossarySuggestionList).where(
                    GlossarySuggestionList.recording_id == recording.id
                )
            )
        ).scalar_one()
        stored.updated_at = utc_now() - timedelta(minutes=20)
        session.add(stored)
        await session.commit()
    # The lost claim reads as failed, and a new run takes the list.
    assert (await _call(harness, meeting["owner"], recording)).json()[
        "status"
    ] == "error"
    await _call(harness, meeting["viewer"], recording, "generate")

    name, lost_args, _ = stub_celery_dispatch[0]
    glossary_task.generate_glossary_suggestions_task(*lost_args)

    assert llm.prompts == []
    stored = await _stored_list(harness, recording)
    assert stored.status == "generating" and stored.suggestions == []


@pytest.mark.anyio
async def test_a_meeting_too_long_for_a_window_the_backend_cannot_measure_fails_plainly(
    harness, meeting, ai, llm, stub_celery_dispatch
) -> None:
    def refuse(prompt, timeout=None, max_tokens=4096):
        raise ContextWindowExceededError("refused")

    llm.generate_text = refuse
    await _call(harness, meeting["viewer"], meeting["recording"], "generate")
    _run_dispatched(stub_celery_dispatch)

    read = (await _call(harness, meeting["owner"], meeting["recording"])).json()
    assert read["error_message"] == glossary_task.TOO_LONG_MESSAGE


@pytest.mark.anyio
async def test_deleting_the_meeting_removes_its_suggestions_and_dismissals(
    harness, meeting, ai, llm, stub_celery_dispatch
) -> None:
    recording, viewer = meeting["recording"], meeting["viewer"]
    await _call(harness, viewer, recording, "generate")
    _run_dispatched(stub_celery_dispatch)
    dismissed = await _call(
        harness, viewer, recording, "dismiss", json={"term": "Larkspur"}
    )
    assert dismissed.status_code == 200, dismissed.text

    async with harness.session_maker() as session:
        await session.delete(await session.get(Recording, recording.id))
        await session.commit()
        lists = (await session.execute(select(GlossarySuggestionList))).all()
        dismissals = (await session.execute(select(GlossarySuggestionDismissal))).all()
    assert lists == [] and dismissals == []
