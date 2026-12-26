"""requirements/backend.lock must match the files it was compiled from.

docker/Dockerfile.api installs the lock with ``--require-hashes``, so a change
to backend.txt or base.txt reaches the API image only once the lock is
refreshed. Dependabot moves the pins and leaves the lock alone, so its pull
requests fail here until someone refreshes it.
"""

from __future__ import annotations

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
    changed = declared.keys() ^ direct
    for name in declared.keys() & direct:
        (pin,) = locked[name].specifier
        if (
            not declared[name].specifier.contains(pin.version, prereleases=True)
            or not declared[name].extras <= locked[name].extras
        ):
            changed.add(name)
    assert not changed, f"{REFRESH}: {', '.join(sorted(changed))}"
