"""CI's split of this suite drops no test, and says so when one goes missing."""

import json
from pathlib import Path

import pytest

from backend.tests.suite_shards import files_of_shard
from scripts.check_test_shards import main, problems

SUITE = [f"tests/test_{file}.py::test_{n}" for file in range(9) for n in range(file)]


def _reports(shards: int) -> dict[str, dict[str, list[str]]]:
    return {
        f"part {shard}": {
            "collected": SUITE,
            "ran": [
                test
                for test in SUITE
                if test.split("::")[0] in files_of_shard(SUITE, shard, shards)
            ],
        }
        for shard in range(1, shards + 1)
    }


@pytest.mark.parametrize("shards", [1, 2, 3, 12])
def test_the_parts_add_up_to_the_suite(shards: int) -> None:
    assert problems(_reports(shards)) == []


def test_a_split_that_drops_or_repeats_a_test_is_reported() -> None:
    dropped = _reports(2)
    lost = dropped["part 1"]["ran"].pop()
    assert problems(dropped) == [f"Never ran: {lost}"]

    repeated = _reports(2)
    repeated["part 2"]["ran"].append(lost)
    assert problems(repeated) == [f"Ran more than once: {lost}"]


def test_a_part_that_never_reported_is_a_failure() -> None:
    reports = _reports(2)
    del reports["part 2"]
    assert problems(reports)
    assert problems({}) == ["No test job reported."]


def test_parts_that_collected_different_suites_are_a_failure() -> None:
    reports = _reports(2)
    reports["part 2"]["collected"] = [*SUITE, "tests/test_new.py::test_added"]
    assert problems(reports) == [
        "part 2 collected a different suite from the other jobs.",
        "Never ran: tests/test_new.py::test_added",
    ]


def test_skipped_tests_are_named_without_failing_the_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = []
    for shard, report in enumerate(_reports(2).values(), 1):
        paths.append(str(tmp_path / f"{shard}.json"))
        Path(paths[-1]).write_text(
            json.dumps({**report, "skipped": report["ran"][:shard]})
        )

    assert main(paths) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "Every collected test ran once, 3 of them skipped." in lines
    assert sum(line.startswith("Skipped: tests/test_") for line in lines) == 3
