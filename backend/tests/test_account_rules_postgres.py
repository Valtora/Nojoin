"""What only PostgreSQL can show about usernames and old invitations.

Two requests at once cannot take names that differ only in capitals, and the
migration revokes the open invitations whose maker may no longer invite. Skips
unless NOJOIN_TEST_POSTGRES_URL names a server. Every name here is made up.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import Session, select

from backend.api.v1.endpoints import users
from backend.core.db import driver_urls
from backend.models.user import User, UserCreate
from backend.services import usernames
from backend.tests.postgres_setup import (
    ALEMBIC_INI,
    fresh_schema,
    migrate_empty_database,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA = "account_rules_test"
BEFORE = "edb027025874"
REVOKE_WITHOUT_MAKER = "c81f5e0a9d24"


@pytest.fixture
def engine(postgres_test_url: str):
    importlib.import_module("backend.models.registry")
    engine = create_engine(
        driver_urls(postgres_test_url)[1],
        connect_args={"options": f"-csearch_path={SCHEMA},public"},
    )
    with engine.begin() as connection:
        connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    fresh_schema(engine, SCHEMA)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.mark.anyio
async def test_two_requests_at_once_cannot_take_one_name_in_other_capitals(
    engine, postgres_test_url, monkeypatch
) -> None:
    # Each request waits, after reading the names, for the other to read them
    # too, for up to two seconds. Without the lock both find the name free.
    # With it, the second reads only once the first has committed.
    real_read = usernames._taken_keys
    reads: list[int] = []
    both_read = asyncio.Event()

    async def read_together(db, **kwargs):
        taken = await real_read(db, **kwargs)
        reads.append(len(taken))
        if len(reads) == 2:
            both_read.set()
        try:
            await asyncio.wait_for(both_read.wait(), timeout=2)
        except TimeoutError:
            pass
        return taken

    async def no_demo_recording(*args, **kwargs) -> None:
        return None

    monkeypatch.setattr(usernames, "_taken_keys", read_together)
    monkeypatch.setattr(users, "seed_demo_data", no_demo_recording)
    owner = SimpleNamespace(id=1, role="owner", is_superuser=True)
    async_engine = create_async_engine(
        driver_urls(postgres_test_url)[0],
        connect_args={"server_settings": {"search_path": f"{SCHEMA},public"}},
    )
    try:
        async with (
            AsyncSession(async_engine, expire_on_commit=False) as first,
            AsyncSession(async_engine, expire_on_commit=False) as second,
        ):
            results = await asyncio.gather(
                *(
                    users.create_user(
                        db=db,
                        user_in=UserCreate(username=name, password="password123"),
                        current_user=owner,
                    )
                    for db, name in ((first, "alice"), (second, "Alice"))
                ),
                return_exceptions=True,
            )
    finally:
        await async_engine.dispose()

    refused = [r for r in results if isinstance(r, HTTPException)]
    assert [r.detail for r in refused] == [usernames.USERNAME_TAKEN_DETAIL]
    assert reads == [0, 1]
    with Session(engine) as session:
        assert len(session.exec(select(User.id)).all()) == 1


@pytest.fixture
def scratch_database(postgres_test_url: str) -> Iterator[str]:
    admin_url = (
        make_url(postgres_test_url)
        .set(drivername="postgresql")
        .render_as_string(hide_password=False)
    )
    name = f"nojoin_invitation_makers_{uuid4().hex[:12]}"
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    try:
        yield (
            make_url(admin_url).set(database=name).render_as_string(hide_password=False)
        )
    finally:
        with psycopg.connect(admin_url, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


# id, username, active, superuser, role
MAKERS = [
    (1, "olive", True, True, "owner"),
    (2, "adam", True, False, "admin"),
    (3, "dana", True, False, "user"),  # an administrator once
    (4, "Olive", False, False, "admin"),  # deactivated, and a name like 1's
]

# code, maker, expired, max uses, used, revoked afterwards
INVITATIONS = [
    ("by-owner", 1, False, None, 3, False),
    ("by-admin", 2, False, 1, 0, False),
    ("by-demoted", 3, False, 5, 2, True),
    ("by-demoted-no-limit", 3, False, 0, 2, True),
    ("by-demoted-used-up", 3, False, 1, 1, False),
    ("by-demoted-expired", 3, True, 1, 0, False),
    ("by-deactivated", 4, False, 1, 0, True),
    ("by-deleted", None, False, 1, 0, True),
]


def test_the_migration_revokes_open_invitations_without_a_maker_who_may_invite(
    scratch_database: str,
) -> None:
    migrate_empty_database(scratch_database, BEFORE)
    with psycopg.connect(scratch_database) as conn:
        for maker in MAKERS:
            conn.execute(
                "INSERT INTO users (id, created_at, updated_at, username,"
                " hashed_password, is_active, is_superuser, role,"
                " force_password_change)"
                " VALUES (%s, now(), now(), %s, 'x', %s, %s, %s, false)",
                maker,
            )
        for code, maker_id, expired, max_uses, used, _ in INVITATIONS:
            conn.execute(
                "INSERT INTO invitations (created_at, updated_at, code, role,"
                " expires_at, max_uses, used_count, is_revoked, created_by_id)"
                " VALUES (now(), now(), %s, 'user',"
                " CASE WHEN %s THEN timestamp '2026-01-01' END, %s, %s, false, %s)",
                (code, expired, max_uses, used, maker_id),
            )

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            str(ALEMBIC_INI),
            "upgrade",
            REVOKE_WITHOUT_MAKER,
        ],
        cwd=REPO_ROOT,
        env={**os.environ, "DATABASE_URL": scratch_database},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    with psycopg.connect(scratch_database) as conn:
        revoked = dict(
            conn.execute("SELECT code, is_revoked FROM invitations").fetchall()
        )
    assert revoked == {code: expected for code, *_, expected in INVITATIONS}
