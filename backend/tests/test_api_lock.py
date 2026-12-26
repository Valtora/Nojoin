"""requirements/backend.lock must match the files it was compiled from.

docker/Dockerfile.api installs the lock with ``--require-hashes``, so a change
to backend.txt or base.txt reaches the API image only once the lock is
refreshed. Dependabot moves the pins and leaves the lock alone, so its pull
requests fail here until someone refreshes it.
"""

from __future__ import annotations

import importlib.metadata
import re

from packaging.requirements import Requirement

from backend.tests.test_api_worker_import_boundary import (
    REQUIREMENTS,
    _normal,
    _pins,
)

REFRESH = (
    "requirements/backend.lock no longer matches backend.txt and base.txt. "
    'Refresh it with the command under "The API Image Lock" in '
    "docs/DEVELOPMENT.md"
)


def _asked_for(
    declared: dict[str, Requirement], locked: dict[str, Requirement]
) -> dict[str, set[str]]:
    """Each package the files or a locked package ask for, and the extras asked.

    A locked package's own requirements come from the copy installed here. One
    installed at another version than the lock's, as an AI SDK may be, can need
    packages the lock rightly leaves out, so those are not counted.
    """
    asked = {name: set(pin.extras) for name, pin in declared.items()}
    for name, pin in locked.items():
        try:
            installed = importlib.metadata.distribution(name)
        except importlib.metadata.PackageNotFoundError:
            continue
        same = pin.specifier.contains(installed.version, prereleases=True)
        for needed in map(Requirement, installed.requires or []):
            needed_name = _normal(needed.name)
            if (same or needed_name in locked) and (
                needed.marker is None
                or any(
                    needed.marker.evaluate({"extra": extra})
                    for extra in pin.extras or {""}
                )
            ):
                asked.setdefault(needed_name, set()).update(needed.extras)
    return asked


def test_the_demo_server_runs_the_locked_web_stack() -> None:
    lock = (REQUIREMENTS / "backend.lock").read_text(encoding="utf-8")
    locked = {
        _normal(pin.name): pin.specifier
        for pin in map(Requirement, re.findall(r"^\S+==\S+", lock, re.MULTILINE))
    }
    demo = _pins("../demo/server/requirements.txt")
    assert demo
    for pin in demo:
        assert pin.specifier == locked[_normal(pin.name)], (
            f"demo/server/requirements.txt has {pin}, and requirements/backend.lock "
            f"{pin.name}{locked[_normal(pin.name)]}. Copy the lock's version"
        )


def test_the_lock_matches_the_files_it_was_compiled_from() -> None:
    text = (REQUIREMENTS / "backend.lock").read_text(encoding="utf-8")
    locked: dict[str, Requirement] = {}
    direct: set[str] = set()
    # Each entry is a pin, its hashes, and comments naming what asked for it.
    for entry in re.split(r"^(?=[A-Za-z0-9])", text, flags=re.MULTILINE)[1:]:
        requirement = Requirement(entry.split(" \\\n", 1)[0])
        assert "--hash=sha256:" in entry, f"{requirement} has no hash"
        locked[_normal(requirement.name)] = requirement
        if re.search(r"-r requirements/(?:backend|base)\.txt$", entry, re.MULTILINE):
            direct.add(_normal(requirement.name))

    declared = {_normal(pin.name): pin for pin in _pins("backend.txt")}
    asked = _asked_for(declared, locked)
    changed = (declared.keys() ^ direct) | (asked.keys() - locked.keys())
    for name in declared.keys() & direct:
        (pin,) = locked[name].specifier
        if (
            not declared[name].specifier.contains(pin.version, prereleases=True)
            or asked[name] != locked[name].extras
        ):
            changed.add(name)
    assert not changed, f"{REFRESH}: {', '.join(sorted(changed))}"
