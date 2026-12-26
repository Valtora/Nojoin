from typing import Any, Optional

from sqlalchemy import JSON, BigInteger, Column, ForeignKey
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, Relationship

from backend.models.base import BaseDBModel
from backend.models.recording import Recording


class ChatMessage(BaseDBModel, table=True):
    __tablename__ = "chat_messages"

    recording_id: int = Field(
        sa_column=Column(
            BigInteger, ForeignKey("recordings.id", ondelete="CASCADE"), index=True
        )
    )
    user_id: int = Field(
        sa_column=Column(
            BigInteger, ForeignKey("users.id", ondelete="CASCADE"), index=True
        )
    )
    role: str = Field(description="Role of the message sender: 'user' or 'assistant'")
    content: str = Field(description="Content of the chat message")
    # The notes an answer proposes, until its asker accepts or dismisses them.
    # Written and decided by backend/utils/notes_proposal.py alone.
    notes_proposal: Optional[dict[str, Any]] = Field(
        default=None,
        sa_column=Column(
            JSON(none_as_null=True).with_variant(
                JSONB(none_as_null=True), "postgresql"
            ),
            nullable=True,
        ),
    )

    # Relationships
    recording: Optional["Recording"] = Relationship(back_populates="chat_messages")
