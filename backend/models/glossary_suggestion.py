"""A meeting's glossary suggestions, and the ones each person dismissed.

**Glossary** on the meeting page asks the AI for the projects, products,
acronyms and jargon a meeting used that are not in the glossary yet, and for
words its transcript probably misheard. There is one list per meeting, shared
by everyone who can open the meeting, and whoever presses **Suggest terms** or
**Refresh** replaces it. A run claims the list (``status`` ``generating`` and
its ``run_id``) the way notes claim the transcript row
(``backend/utils/generation_claim.py``), so a meeting has one run at a time and
a run lost with its worker can be claimed again once its claim expires.

A dismissal belongs to one person and one meeting and names the term in the
glossary's own key (``backend/utils/glossary_suggestions.py``), so it outlives
a Refresh and hides nothing from anyone else.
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


class GlossarySuggestionList(BaseDBModel, table=True):
    __tablename__ = "glossary_suggestion_lists"
    __table_args__ = (
        UniqueConstraint(
            "recording_id", name="uq_glossary_suggestion_lists_recording_id"
        ),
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
    # Each item: term, kind, line (the glossary line Add writes) and heard_as.
    suggestions: List[Dict[str, Any]] = Field(
        default_factory=list,
        sa_column=Column(
            JSON().with_variant(JSONB(), "postgresql"),
            nullable=False,
            server_default=sa.text("'[]'"),
        ),
    )
    # Whoever started the current or last run. Their AI settings ran it, and
    # only they read its stored error.
    requested_by_user_id: Optional[int] = Field(
        default=None,
        sa_column=Column(
            BigInteger,
            ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    generated_at: Optional[datetime] = Field(default=None, sa_type=sa.DateTime)


class GlossarySuggestionDismissal(BaseDBModel, table=True):
    __tablename__ = "glossary_suggestion_dismissals"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "recording_id",
            "term_key",
            name="uq_glossary_suggestion_dismissals_user_recording_term",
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
    term_key: str = Field(max_length=255)
