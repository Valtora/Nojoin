"""One built API app for the tests that call routes over HTTP.

FastAPI resolves an included router's routes when the first request arrives,
and Nojoin's whole router takes 0.1 to 0.3 s. A test that made its own app paid
that every time. ``shared_api_app`` hands out an app that keeps its resolved routes
from one test to the next.

Two calls in one test get two apps, so each has its own overrides. The
``reclaim_api_apps`` fixture in ``conftest.py`` takes them back when the test
ends and clears their overrides. An app a test changed in any other way
(middleware, an exception handler, a route) is dropped, and the next call
builds a new one.

A test of how ``create_app`` builds the app calls that instead.
"""

from collections import defaultdict
from typing import Any

from fastapi import APIRouter, FastAPI

# At import, so at collection: a test that stubs a backend module must not be
# the first to import the routes that read it.
from backend.api.v1.api import api_router

_built: dict[tuple[int, str], list[tuple[FastAPI, tuple[Any, ...]]]] = defaultdict(list)
_lent: dict[tuple[int, str], int] = defaultdict(int)


def shared_api_app(router: APIRouter = api_router, prefix: str = "/api/v1") -> FastAPI:
    """An app serving ``router`` (the whole API by default), with no overrides."""
    key = (id(router), prefix)
    apps = _built[key]
    if _lent[key] == len(apps):
        app = FastAPI()
        app.include_router(router, prefix=prefix)
        apps.append((app, _shape(app)))
    app = apps[_lent[key]][0]
    _lent[key] += 1
    return app


def _shape(app: FastAPI) -> tuple[Any, ...]:
    return (
        list(app.router.routes),
        list(app.user_middleware),
        dict(app.exception_handlers),
        dict(app.state._state),
        app.router.lifespan_context,
    )


def reclaim_api_apps() -> None:
    """Make every app handed out since the last call ready for the next test."""
    for key in _lent:
        _built[key] = [
            (app, shape) for app, shape in _built[key] if _shape(app) == shape
        ]
        for app, _ in _built[key]:
            app.dependency_overrides = {}
    _lent.clear()
