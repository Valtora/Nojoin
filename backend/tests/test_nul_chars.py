"""The shared helpers that drop NUL from text stored without a request (#1142)."""

from __future__ import annotations

import json
import sys

import pytest

from backend.utils.nul_chars import json_loads_without_nul, strip_nul, without_nul


def test_strip_nul_drops_every_nul_and_nothing_else() -> None:
    assert strip_nul("\x00Bud\x00get\x00 review\x00") == "Budget review"
    assert strip_nul("caf\u00e9 \ufffd\t\n") == "caf\u00e9 \ufffd\t\n"


def test_a_utf16_file_read_as_utf8_keeps_its_words() -> None:
    """The commonest source of NULs: dropping them leaves the text readable."""
    misread = "Quarterly plan".encode("utf-16-le").decode("utf-8")

    assert strip_nul(misread) == "Quarterly plan"


def test_without_nul_walks_keys_and_items_at_any_depth() -> None:
    value = {
        "na\x00me": "Alice\x00 Example",
        "attendees": [{"email": "bob@example.com", "name": ("Bob\x00", None, 3)}],
        "count": 2,
        "flag": True,
        "missing": None,
    }

    assert without_nul(value) == {
        "name": "Alice Example",
        "attendees": [{"email": "bob@example.com", "name": ("Bob", None, 3)}],
        "count": 2,
        "flag": True,
        "missing": None,
    }


def test_without_nul_follows_nesting_deeper_than_the_recursion_limit() -> None:
    depth = sys.getrecursionlimit() * 5
    value: object = {"na\x00me": "Alice\x00 Example"}
    for _ in range(depth):
        value = [value]

    cleaned = without_nul(value)

    for _ in range(depth):
        assert isinstance(cleaned, list) and len(cleaned) == 1
        cleaned = cleaned[0]
    assert cleaned == {"name": "Alice Example"}


def test_without_nul_cleans_a_shared_item_once_and_refuses_a_cycle() -> None:
    shared = ["Bob\x00 Sample"]
    assert without_nul({"a": shared, "b": (shared, shared)}) == {
        "a": ["Bob Sample"],
        "b": (["Bob Sample"], ["Bob Sample"]),
    }

    looped: list[object] = ["x\x00"]
    looped.append(looped)
    with pytest.raises(ValueError, match="Circular"):
        without_nul(looped)


@pytest.mark.parametrize("value", [None, 0, 1.5, True, b"\x00raw"])
def test_without_nul_leaves_other_values_as_they_are(value: object) -> None:
    assert without_nul(value) is value


def test_the_escape_in_a_model_answer_is_dropped() -> None:
    answer = json.dumps({"title": "Launch\x00 review", "tags": ["a\x00"]})
    assert "\\u0000" in answer

    assert json_loads_without_nul(answer) == {"title": "Launch review", "tags": ["a"]}


def test_a_raw_nul_in_a_model_answer_no_longer_fails_the_decode() -> None:
    answer = '{"title": "Launch\x00 review"}\x00'
    with pytest.raises(json.JSONDecodeError):
        json.loads(answer)

    assert json_loads_without_nul(answer) == {"title": "Launch review"}


def test_an_escaped_backslash_is_not_a_nul() -> None:
    assert json_loads_without_nul(r'{"path": "C:\\u0000"}') == {"path": "C:\\u0000"}


def test_an_answer_that_is_not_json_still_raises() -> None:
    with pytest.raises(json.JSONDecodeError):
        json_loads_without_nul("The model refused.")
