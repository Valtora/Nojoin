"""Request parameters bounded to what Postgres accepts for them.

FastAPI parses an integer parameter into a Python ``int`` of any size, and
Postgres refuses a value beyond the type it binds the parameter as only when
the query runs, which answered 500 (#923). These types refuse such a value in
validation instead, with the 422 body every other invalid parameter gets.

They hold only constraints, so a route keeps a plain default and an MCP tool
that calls it directly passes plain values. Those calls skip FastAPI's
validation, so a tool that hands a caller's value on to a route takes the same
type in its own signature, where the MCP SDK validates it.

``RowId`` and the two maxima come from ``backend/models/int_bounds.py``, where
request models the worker imports can use them too.

Text has a limit of the same kind: Postgres cannot hold a NUL character, and
refuses one in a query parameter when the query runs, which answered 500 from
the recordings list's search (#973). ``backend/api/nul_text.py`` now refuses a
NUL in any request text and any MCP tool argument (#1137), so no parameter
needs a type for it. ``SearchText`` came first and still refuses one in
validation, for a caller that reaches its route by neither of those paths.
"""

from typing import Annotated

from annotated_types import Ge, Le
from fastapi import Query
from pydantic import AfterValidator
from pydantic_core import PydanticCustomError

from backend.api.nul_text import NUL, NUL_ERROR_MESSAGE, NUL_ERROR_TYPE
from backend.models.int_bounds import BIGINT_MAX, INTEGER_MAX, RowId

__all__ = [
    "BIGINT_MAX",
    "INTEGER_MAX",
    "PageLimit",
    "PageOffset",
    "RevisionCursor",
    "RowId",
    "RowIdsQuery",
    "SearchText",
]

RowIdsQuery = Annotated[list[RowId] | None, Query()]
"""A repeated query parameter of row ids, such as ``tag_ids=3&tag_ids=7``."""

RevisionCursor = Annotated[int, Ge(0), Le(BIGINT_MAX)]
"""A transcript's revision cursor, the id of the last utterance event read."""

PageOffset = Annotated[int, Ge(0), Le(INTEGER_MAX)]
"""How many rows a list skips, its ``skip``."""

PageLimit = Annotated[int, Ge(0), Le(INTEGER_MAX)]
"""The most rows a list returns, its ``limit``."""


def _refuse_nul(value: str) -> str:
    if NUL in value:
        raise PydanticCustomError(NUL_ERROR_TYPE, NUL_ERROR_MESSAGE)
    return value


SearchText = Annotated[str, AfterValidator(_refuse_nul)]
"""Free text a route searches for, such as the recordings list's ``q``."""
