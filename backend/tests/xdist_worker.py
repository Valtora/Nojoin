"""Give each pytest-xdist worker a database and a temp directory of its own.

With ``pytest -n 4`` four processes run the suite at once, against the one
server ``NOJOIN_TEST_POSTGRES_URL`` names. Tests share schema names, take locks
and empty tables, so each worker makes a database, ``nojoin_test_gw0`` for the
first, and points the variable at it. The cleanup tests sweep the system temp
directory, so each worker gets one of those too.

``conftest.py`` imports this first, because the variable and the temp directory
are read as other modules load. It does nothing in a run without ``-n``, and
nothing in the process that hands out the tests, which runs none.
"""

import os
import shutil
import tempfile

import psycopg
from sqlalchemy.engine import make_url

WORKER = os.environ.get("PYTEST_XDIST_WORKER")
_URL_ENV = "NOJOIN_TEST_POSTGRES_URL"
_server_url = os.environ.get(_URL_ENV)
# Tests name paths here that they never create, and pytest keeps ``tmp_path`` here.
SYSTEM_TEMP_DIR = tempfile.gettempdir()
_temp_dir: str | None = None


def _drop_worker_database(admin: psycopg.Connection) -> None:
    name = make_url(os.environ[_URL_ENV]).database
    admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _admin() -> psycopg.Connection:
    url = make_url(_server_url).set(drivername="postgresql")
    return psycopg.connect(url.render_as_string(hide_password=False), autocommit=True)


if WORKER:
    _temp_dir = tempfile.mkdtemp(prefix=f"nojoin-test-{WORKER}-")
    os.environ["TMPDIR"] = _temp_dir
    tempfile.tempdir = None
    if _server_url:
        _url = make_url(_server_url)
        _url = _url.set(database=f"{_url.database}_{WORKER}")
        os.environ[_URL_ENV] = _url.render_as_string(hide_password=False)
        with _admin() as _connection:
            # A run that was killed leaves its database behind.
            _drop_worker_database(_connection)
            _connection.execute(f'CREATE DATABASE "{_url.database}"')


def remove_worker_resources() -> None:
    """Drop this worker's database and temp directory. Does nothing outside one."""
    if _temp_dir is None:
        return
    if _server_url:
        with _admin() as connection:
            _drop_worker_database(connection)
    shutil.rmtree(_temp_dir, ignore_errors=True)
