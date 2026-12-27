"""The drivers and settings backend.core.db picks for a DATABASE_URL.

SQLAlchemy 2.1 changed the driver a bare ``postgresql://`` means from psycopg2
to psycopg 3, and the backend broke on the upgrade because it had relied on
the default. These pin both drivers by name, and building the engines proves
each one is installed.

The engines also turn off PostgreSQL's compiling of queries (JIT) for every
connection they open: a search of 155 meetings spent most of its time on it.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import create_async_engine

from backend.core.db import driver_urls, engine_connect_args

COMPOSE_URL = "postgresql://postgres:secret@db:5432/nojoin"


def test_a_compose_url_names_asyncpg_for_the_api_and_psycopg_for_the_workers():
    async_url, sync_url = driver_urls(COMPOSE_URL)

    assert async_url == "postgresql+asyncpg://postgres:secret@db:5432/nojoin"
    assert sync_url == "postgresql+psycopg://postgres:secret@db:5432/nojoin"


def test_both_drivers_are_installed():
    async_url, sync_url = driver_urls(COMPOSE_URL)

    # Neither engine connects until it is used, so no server is needed.
    async_engine = create_async_engine(async_url)
    sync_engine = create_engine(sync_url)
    try:
        assert async_engine.dialect.driver == "asyncpg"
        assert sync_engine.dialect.driver == "psycopg"
    finally:
        sync_engine.dispose()
        async_engine.sync_engine.dispose()


def test_a_url_that_is_not_bare_postgres_is_used_as_given():
    assert driver_urls("sqlite:///./test.db") == (
        "sqlite:///./test.db",
        "sqlite:///./test.db",
    )


def test_a_url_that_is_not_postgres_gets_no_postgres_setting():
    assert engine_connect_args("sqlite:///./test.db") == {}


def test_the_options_a_url_already_has_are_kept(monkeypatch):
    # libpq passes over the variable when the URL has options, and so does this.
    monkeypatch.setenv("PGOPTIONS", "-c statement_timeout=5000")
    _, sync_url = driver_urls(f"{COMPOSE_URL}?options=-csearch_path%3Dnojoin")
    assert engine_connect_args(sync_url) == {
        "options": "-c jit=off -csearch_path=nojoin"
    }


def test_the_options_in_the_environment_are_kept(monkeypatch):
    monkeypatch.setenv("PGOPTIONS", "-c statement_timeout=5000")
    _, sync_url = driver_urls(COMPOSE_URL)
    assert engine_connect_args(sync_url) == {
        "options": "-c jit=off -c statement_timeout=5000"
    }


# The module's own engines, in a process whose DATABASE_URL is a server. The
# rollback is what the pool does to a connection it hands out again.
_SHOW_JIT = """
import asyncio
from sqlalchemy import text
from backend.core.db import engine, sync_engine

async def api():
    async with engine.connect() as connection:
        await connection.rollback()
        return (await connection.execute(text("SHOW jit"))).scalar_one()

with sync_engine.connect() as connection:
    connection.rollback()
    print(connection.execute(text("SHOW jit")).scalar_one(), asyncio.run(api()))
"""


def test_neither_the_api_nor_the_workers_compile_queries(postgres_test_url: str):
    shown = subprocess.run(
        [sys.executable, "-c", _SHOW_JIT],
        cwd=Path(__file__).resolve().parents[2],
        env={**os.environ, "DATABASE_URL": postgres_test_url},
        capture_output=True,
        text=True,
    )

    assert shown.stdout.split() == ["off", "off"], shown.stderr
