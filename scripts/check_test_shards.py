#!/usr/bin/env python3
"""Fail unless CI's backend test jobs ran every test once between them.

Usage: check_test_shards.py REPORT...

Each report comes from one job's ``pytest --shard=I/N --shard-report=FILE``
(backend/tests/suite_shards.py). Every job collects the whole suite, so the
reports must agree on what it holds, and each test in it must have run in one
job and no other. A skipped test counts as run, so the skips are listed by name.
"""

import json
import sys
from collections import Counter
from pathlib import Path

SHOWN = 20


def problems(reports: dict[str, dict[str, list[str]]]) -> list[str]:
    """What is wrong with the split, one line each. An empty list means nothing."""
    if not reports:
        return ["No test job reported."]
    found: list[str] = []
    suite = Counter(next(iter(reports.values()))["collected"])
    for name, report in reports.items():
        if Counter(report["collected"]) != suite:
            found.append(f"{name} collected a different suite from the other jobs.")
        suite |= Counter(report["collected"])
    if not suite:
        found.append("No test was collected.")
    ran = Counter(test for report in reports.values() for test in report["ran"])
    found += [f"Never ran: {test}" for test in sorted(suite - ran)]
    found += [f"Ran more than once: {test}" for test in sorted(ran - suite)]
    return found


def main(paths: list[str]) -> int:
    reports = {path: json.loads(Path(path).read_text()) for path in paths}
    for path, report in reports.items():
        print(f"{path}: {len(report['ran'])} of {len(report['collected'])} tests")
    found = problems(reports)
    for line in found[:SHOWN]:
        print(line, file=sys.stderr)
    if len(found) > SHOWN:
        print(f"... and {len(found) - SHOWN} more.", file=sys.stderr)
    skipped = sorted(test for report in reports.values() for test in report["skipped"])
    if not found:
        print(f"Every collected test ran once, {len(skipped)} of them skipped.")
    for test in skipped:
        print(f"Skipped: {test}")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
