"""Run part of the suite, and report which tests ran, so CI can split it by job.

``pytest --shard=2/3`` runs the second of three parts. (With a space pytest
reads ``2/3`` as a path before it knows the option.) Whole files go to one
part, so what a file builds once is built once, and the parts hold about the
same number of tests. Every part collects the whole suite and works out the
same split.

``--shard-report=FILE`` writes what this run collected, what it ran, and which
of those it skipped. ``scripts/check_test_shards.py`` reads the reports of every
part and fails unless each test collected ran in exactly one of them. It also
lists the skips, so a tool or service CI has lost shows there.

``conftest.py`` imports the hooks below, which makes them its own.
"""

import json
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest

# A file costs its imports and module fixtures as well as its tests.
_FILE_WEIGHT = 4
_suite: list[str] = []
_ran: list[str] = []
_skipped: list[str] = []


def files_of_shard(test_ids: Iterable[str], shard: int, shards: int) -> set[str]:
    """The files part ``shard`` runs, counted from 1. The largest are dealt first."""
    sizes = Counter(test_id.split("::", 1)[0] for test_id in test_ids)
    loads = [0] * shards
    chosen: set[str] = set()
    for file, size in sorted(sizes.items(), key=lambda entry: (-entry[1], entry[0])):
        lightest = loads.index(min(loads))
        loads[lightest] += size + _FILE_WEIGHT
        if lightest == shard - 1:
            chosen.add(file)
    return chosen


def _parse_shard(value: str) -> tuple[int, int]:
    shard, _, shards = value.partition("/")
    if not (shard.isdigit() and shards.isdigit() and 1 <= int(shard) <= int(shards)):
        raise pytest.UsageError(
            f"--shard takes I/N, such as --shard=2/3, not {value!r}"
        )
    return int(shard), int(shards)


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("shards")
    group.addoption("--shard", metavar="I/N", help="run part I of N of the suite")
    group.addoption(
        "--shard-report",
        metavar="FILE",
        help="write which tests were collected and ran",
    )


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    _suite[:] = [item.nodeid for item in items]
    # Under pytest-xdist only the workers collect, and only the main process
    # writes the report.
    if hasattr(config, "workeroutput") and config.getoption("--shard-report", None):
        config.workeroutput["suite"] = _suite
    shard = config.getoption("--shard", None)
    if not shard:
        return
    files = files_of_shard(_suite, *_parse_shard(shard))
    kept, dropped = [], []
    for item in items:
        (kept if item.nodeid.split("::", 1)[0] in files else dropped).append(item)
    config.hook.pytest_deselected(items=dropped)
    items[:] = kept


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: Any) -> None:
    _suite[:] = getattr(node, "workeroutput", {}).get("suite", _suite)


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    # An expected failure is reported as a skip too, but the test did run.
    if report.skipped and not hasattr(report, "wasxfail"):
        _skipped.append(report.nodeid)
    if report.when == "teardown":
        _ran.append(report.nodeid)


def write_shard_report(config: pytest.Config) -> None:
    path = config.getoption("--shard-report", None)
    if path and not hasattr(config, "workeroutput"):
        report = {"collected": _suite, "ran": _ran, "skipped": _skipped}
        Path(path).write_text(json.dumps(report))
