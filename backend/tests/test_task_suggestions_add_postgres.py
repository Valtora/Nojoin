"""Two Adds of the same suggested tasks at once, on a real PostgreSQL (#1336).

An Add records the ``added`` choice before it makes the task, and the choices'
unique key decides a race: the second request waits on the first one's insert,
fails once it commits, and makes nothing. Requests choosing the same
suggestions insert in one order, so neither holds one the other waits for.
SQLite runs one writer at a time, so this needs Postgres; skips unless
NOJOIN_TEST_POSTGRES_URL names a server.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Iterator
from uuid import uuid4

import psycopg
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlmodel import select

from backend.api.deps import get_current_user, get_db
from backend.api.v1.api import api_router
from backend.api.v1.endpoints.transcripts import routes_task_suggestions as routes
from backend.models.recording import Recording, RecordingStatus
from backend.models.task import UserTask, UserTaskRecording
from backend.models.task_suggestion import TaskSuggestionChoice, TaskSuggestionList
from backend.models.user import User
from backend.tests.postgres_setup import migrate_empty_database
from backend.tests.test_timeline_notes_api import OWNER_ID, _session_user
from backend.tests.test_timeline_notes_migration_postgres import _psycopg_url
from backend.utils.task_suggestions import TaskSuggestion

PUBLIC_ID = "rec-tasks"
BUDGET = TaskSuggestion(title="Send the revised budget", assignee="Alice Example")
ROOM = TaskSuggestion(title="Book a room for the review")


@pytest.fixture
def database(postgres_test_url: str) -> Iterator[str]:
    """A database of its own, migrated to head."""
    admin_url = _psycopg_url(postgres_test_url)
    name = f"nojoin_task_adds_{uuid4().hex[:12]}"
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    url = make_url(admin_url).set(database=name).render_as_string(hide_password=False)
    try:
        migrate_empty_database(url, "head")
        yield url
    finally:
        with psycopg.connect(admin_url, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture
async def maker(database: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        make_url(database).set(drivername="postgresql+asyncpg")
    )
    try:
        yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.fixture
async def client(
    maker: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncClient]:
    async with maker() as session:
        session.add(
            User(id=OWNER_ID, username="alice", hashed_password="x", role="owner")
        )
        await session.flush()
        session.add(
            Recording(
                id=10,
                name="Weekly sync",
                public_id=PUBLIC_ID,
                meeting_uid="m-10",
                audio_path="/data/10.wav",
                status=RecordingStatus.PROCESSED,
                user_id=OWNER_ID,
            )
        )
        await session.flush()
        session.add(
            TaskSuggestionList(
                recording_id=10,
                status="completed",
                suggestions=[BUDGET.as_dict(), ROOM.as_dict()],
            )
        )
        await session.commit()

    application = FastAPI()
    application.include_router(api_router, prefix="/api/v1")

    async def _db() -> AsyncIterator[AsyncSession]:
        async with maker() as session:
            yield session

    application.dependency_overrides[get_db] = _db
    application.dependency_overrides[get_current_user] = _session_user(OWNER_ID)
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="http://testserver"
    ) as async_client:
        yield async_client


@pytest.mark.anyio
@pytest.mark.parametrize(
    "requests",
    [
        pytest.param([[BUDGET.key], [BUDGET.key]], id="the same suggestion"),
        pytest.param(
            [[BUDGET.key, ROOM.key], [ROOM.key, BUDGET.key]],
            id="two Add alls in opposite orders",
        ),
    ],
)
async def test_two_adds_at_once_make_one_task_for_each_suggestion(
    client: AsyncClient,
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    requests: list[list[str]],
) -> None:
    together = asyncio.Barrier(2)
    read_choices = routes._chosen_keys
    calls = 0

    async def both_find_nothing_chosen(*args) -> set:
        """Hold each request at its first read of the choices until both have it,
        so both go on to insert."""
        nonlocal calls
        calls += 1
        first_read = calls <= 2
        chosen = await read_choices(*args)
        if first_read:
            assert chosen == set()
            await together.wait()
        return chosen

    monkeypatch.setattr(routes, "_chosen_keys", both_find_nothing_chosen)

    responses = await asyncio.wait_for(
        asyncio.gather(
            *(
                client.post(
                    f"/api/v1/transcripts/{PUBLIC_ID}/task-suggestions/add",
                    json={"entries": [{"key": key} for key in keys]},
                )
                for keys in requests
            )
        ),
        timeout=30,
    )

    assert [response.status_code for response in responses] == [200, 200]
    bodies = [response.json() for response in responses]
    keys = Counter(requests[0])
    assert Counter(item["key"] for body in bodies for item in body["added"]) == keys
    assert Counter(key for body in bodies for key in body["already"]) == keys
    titles = {BUDGET.key: BUDGET.title, ROOM.key: ROOM.title}
    async with maker() as session:
        tasks = (await session.execute(select(UserTask.title))).scalars().all()
        links = (await session.execute(select(UserTaskRecording))).all()
        choices = (await session.execute(select(TaskSuggestionChoice.item_key))).all()
    assert Counter(tasks) == Counter(titles[key] for key in keys)
    assert len(links) == len(choices) == len(keys)
