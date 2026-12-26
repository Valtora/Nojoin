"""Helpers the import routes share for batch imports (#993)."""

from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from backend.models.recording import Recording, RecordingStatus
from backend.models.recording_import_file import RecordingImportFile
from backend.models.tag import Tag
from backend.services.tag_ownership import get_or_create_tag, link_recording_tag


async def link_import_tags(
    db: AsyncSession, recording_id: int, user_id: int, names: list[str]
) -> None:
    """Put the user's tags called ``names`` on a recording being created.

    A name the user has no tag for creates one, as adding a tag by name does
    elsewhere. The caller commits, with the recording.
    """
    for name in names:
        tag, _created = await get_or_create_tag(db, Tag, name, user_id)
        await link_recording_tag(db, recording_id, tag.id)


async def load_import_files(
    db: AsyncSession, recording_id: int
) -> list[RecordingImportFile]:
    """The files a joined import is made from, in order; empty for any other."""
    result = await db.execute(
        select(RecordingImportFile)
        .where(RecordingImportFile.recording_id == recording_id)
        .order_by(RecordingImportFile.position)
    )
    return list(result.scalars().all())


async def is_joined_import(db: AsyncSession, recording_id: int) -> bool:
    result = await db.execute(
        select(RecordingImportFile.id)
        .where(RecordingImportFile.recording_id == recording_id)
        .limit(1)
    )
    return result.first() is not None


async def ensure_declared_part(
    db: AsyncSession, recording: Recording, sequence: int
) -> None:
    """Refuse a part of a joined import that none of its files declared (400)."""
    files = await load_import_files(db, recording.id) if recording.id else []
    if files and not any(
        file.first_sequence <= sequence < file.first_sequence + file.part_count
        for file in files
    ):
        raise HTTPException(
            status_code=400,
            detail=f"This import declared no part numbered {sequence}.",
        )


async def ensure_single_file_upload(db: AsyncSession, recording: Recording) -> None:
    """Refuse to finalize ``recording`` as one uploaded file when it is not
    uploading (400), or when it joins several files (409): its parts, put
    back together as one file, would be none of them."""
    if recording.status != RecordingStatus.UPLOADING:
        raise HTTPException(
            status_code=400, detail="Recording is not in uploading state"
        )
    if recording.id is not None and await is_joined_import(db, recording.id):
        raise HTTPException(
            status_code=409,
            detail=(
                "This import joins several files: finalize it with "
                "/import/joined/finalize."
            ),
        )
