"""Dropping NUL characters from text that reaches Postgres without a request.

Postgres cannot store U+0000 in a text column, and jsonb refuses the escape
``\\u0000``. A request that carries one is refused with a 422 (#1137). Text that
arrives any other way, from a parsed document, a calendar provider or an AI
model's answer, is cleaned with these helpers before it is stored (#1142):
refusing it would fail a whole document, sync or generation over a character
nobody can see.

NUL is dropped rather than replaced with U+FFFD. It has no glyph, so dropping it
loses no readable text. Its commonest source was a UTF-16 file read as UTF-8,
where every other byte is NUL. Text and CSV documents now decode UTF-16 they
can recognise (``backend/processing/documents/text_encoding.py``), but one they
cannot is still read as UTF-8, or as Windows-1252 when it is not valid UTF-8:
dropping leaves its ASCII words readable, while U+FFFD would put a visible mark
after every letter, in search, in the embeddings, in the notes prompt and in any
passage a citation quotes. A document's text layer also goes to the vision model
in its prompt, so prompt and stored page agree. U+FFFD stays what it already
means here, a byte that could not be decoded.
"""

from __future__ import annotations

import json
from typing import Any, TypeVar, cast

NUL = "\x00"

_T = TypeVar("_T")


def strip_nul(text: str) -> str:
    """``text`` with every NUL character removed."""
    return text.replace(NUL, "")


def without_nul(value: _T) -> _T:
    """``value`` with every NUL removed from its strings, at any depth.

    Walks the keys and items of dicts, lists and tuples, the shapes JSON and a
    provider's payload decode to. Anything else, None included, is returned as
    it is.
    """
    return cast(_T, _without_nul(value))


_CONTAINERS = (dict, list, tuple)


def _without_nul(value: Any) -> Any:
    """Iterative rather than recursive, as ``nul_locations`` in
    ``backend/api/nul_text.py`` is: ``json.loads`` returns nesting deeper than
    the interpreter's recursion limit lets a recursive walk follow."""
    if not isinstance(value, _CONTAINERS):
        return strip_nul(value) if isinstance(value, str) else value
    # Children are cleaned before their container is rebuilt from them. Every
    # object stays alive inside ``value`` for the whole walk, so an id names
    # one object throughout.
    cleaned: dict[int, Any] = {}
    open_containers: set[int] = set()
    pending: list[tuple[Any, bool]] = [(value, False)]
    while pending:
        item, children_cleaned = pending.pop()
        if children_cleaned or not isinstance(item, _CONTAINERS):
            cleaned[id(item)] = _rebuilt(item, cleaned)
            open_containers.discard(id(item))
            continue
        if id(item) in cleaned:
            continue
        if id(item) in open_containers:
            raise ValueError("Circular reference detected")
        open_containers.add(id(item))
        pending.append((item, True))
        children = (
            [part for pair in item.items() for part in pair]
            if isinstance(item, dict)
            else item
        )
        pending.extend((child, False) for child in children)
    return cleaned[id(value)]


def _rebuilt(item: Any, cleaned: dict[int, Any]) -> Any:
    if isinstance(item, str):
        return strip_nul(item)
    if isinstance(item, dict):
        return {cleaned[id(key)]: cleaned[id(child)] for key, child in item.items()}
    if isinstance(item, list):
        return [cleaned[id(child)] for child in item]
    if isinstance(item, tuple):
        return tuple(cleaned[id(child)] for child in item)
    return item


def json_loads_without_nul(text: str) -> Any:
    """``json.loads`` for a model's answer, with no NUL in the result.

    A raw NUL is dropped before decoding, since JSON allows none outside a
    string and refuses one inside it, and the escape ``\\u0000`` is dropped from
    what decoding gives. Raises ``json.JSONDecodeError`` as ``json.loads`` does.
    """
    return without_nul(json.loads(strip_nul(text)))
