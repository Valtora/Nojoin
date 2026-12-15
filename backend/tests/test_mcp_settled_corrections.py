"""MCP corrections on a settled recording.

A settled recording's canonical lines are its only authority, and the MCP
corrections apply there after the same scope and ownership checks.
"""

from __future__ import annotations

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import text
from sqlmodel import select

from backend.core.security import MCP_READ_SCOPE
from backend.mcp_server.tools_manage import correct_utterance_text
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.tests.test_mcp_tools import anyio_backend as anyio_backend
from backend.tests.test_mcp_tools import (
    bind_mcp_identity,
    seed_canonical_transcript,
    seed_recording_with_speakers,
)
from backend.tests.test_mcp_tools import mcp_context as mcp_context
from backend.tests.test_mcp_tools import (
    no_meeting_edge_dispatch as no_meeting_edge_dispatch,
)
from backend.tests.test_mcp_tools import session_maker as session_maker
from backend.tests.test_mcp_tools import test_user as test_user

pytestmark = pytest.mark.anyio


async def _settled_recording(session_maker, user: User) -> str:
    public_id = await seed_recording_with_speakers(session_maker, user_id=user.id)
    await seed_canonical_transcript(session_maker)
    async with session_maker() as session:
        transcript = (await session.execute(select(Transcript))).scalar_one()
        transcript.settling_state = {"settled": True, "policy": {"enabled": False}}
        await session.commit()
    return public_id


async def _line(session_maker) -> tuple[str, str | None]:
    async with session_maker() as session:
        row = (
            await session.execute(
                text(
                    "SELECT text, text_last_edit_source FROM transcript_utterances "
                    "WHERE public_id = 'u-1'"
                )
            )
        ).one()
    return row[0], row[1]


async def test_a_settled_recording_takes_mcp_corrections_after_scope_and_ownership(
    session_maker,
    test_user: User,
    mcp_context,
    no_meeting_edge_dispatch,
) -> None:
    public_id = await _settled_recording(session_maker, test_user)

    bind_mcp_identity(test_user, scopes=frozenset({MCP_READ_SCOPE}))
    with pytest.raises(ToolError, match="read-only"):
        await correct_utterance_text(public_id, "u-1", "Read-only.")

    stranger = User(
        id=test_user.id + 1, username="stranger", hashed_password="x", settings={}
    )
    bind_mcp_identity(stranger)
    # The route's refusal reaches the assistant as its message.
    with pytest.raises(ToolError, match="^Recording not found$"):
        await correct_utterance_text(public_id, "u-1", "Not yours.")
    assert await _line(session_maker) == ("Hello everyone.", None)

    bind_mcp_identity(test_user)
    result = await correct_utterance_text(public_id, "u-1", "Hello, corrected.")

    assert result["utterance_id"] == "u-1"
    assert await _line(session_maker) == ("Hello, corrected.", "mcp")
