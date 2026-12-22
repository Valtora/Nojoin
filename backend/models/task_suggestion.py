"""A meeting's suggested tasks, and what each person chose to do with them.

**Tasks** on the meeting page asks the AI for the action items a meeting
agreed, each with whom the meeting gave it to and the deadline it set. There is
one list per meeting, shared by everyone who can open the meeting, and whoever
presses **Suggest tasks** or **Refresh** replaces it. A run claims the list
(``status`` ``generating`` and its ``run_id``) as the glossary suggestions do
(``backend/models/glossary_suggestion.py``), so a meeting has one run at a
time and a run lost with its worker can be claimed again once its claim
expires.

A choice belongs to one person and one meeting and names the suggestion by its
key (``backend/utils/task_suggestions.py``): ``dismissed``, or ``added`` once
the suggestion became a task of theirs. Either hides the suggestion from that
person for good, a Refresh included, and from nobody else.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import JSON, BigInteger, Column, ForeignKey, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field

from backend.models.base import BaseDBModel

DISMISSED = "dismissed"
ADDED = "added"


class TaskSuggestionList(BaseDBModel, table=True):
    __tablename__ = "task_suggestion_lists"
    __table_args__ = (
        UniqueConstraint("recording_id", name="uq_task_suggestion_lists_recording_id"),
    )

    recording_id: int = Field(
        sa_column=Column(
            BigInteger,
            ForeignKey("recordings.id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    # pending (never generated), generating, completed or error.
    status: str = Field(default="pending", max_length=16)
    run_id: Optional[UUID] = Field(default=None)
    error_message: Optional[str] = Field(
        default=None, sa_column=Column(Text, nullable=True)
    )
    # Each item: key, title, detail, assignee, due (an ISO date) and due_text.
    suggestions: List[Dict[str, Any]] = Field(
        default_factory=list,
        sa_column=Column(
            JSON().with_variant(JSONB(), "postgresql"),
            nullable=False,
            server_default=sa.text("'[]'"),
        ),
    )
    # Whoever started the current or last run. Their AI provider ran it.
    requested_by_user_id: Optional[int] = Field(
        default=None,
        sa_column=Column(
            BigInteger,
            ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    generated_at: Optional[datetime] = Field(default=None, sa_type=sa.DateTime)


class TaskSuggestionChoice(BaseDBModel, table=True):
    __tablename__ = "task_suggestion_choices"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "recording_id",
            "item_key",
            name="uq_task_suggestion_choices_user_recording_item",
        ),
    )

    recording_id: int = Field(
        sa_column=Column(
            BigInteger,
            ForeignKey("recordings.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    user_id: int = Field(
        sa_column=Column(
            BigInteger,
            ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    # A SHA-256 digest in hexadecimal (item_key in backend/utils/task_suggestions.py).
    item_key: str = Field(max_length=64)
    # dismissed, or added.
    choice: str = Field(max_length=16)
