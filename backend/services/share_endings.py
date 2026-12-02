"""What someone keeps of a shared meeting once they can no longer open it.

Access to a meeting someone else owns ends when the owner removes its share,
when they leave it, or when a sign-in drops the provider group it was shared
with. Two things they left on the meeting are then settled (issue #1093):

- Their tasks that link it remember its name at that moment
  (``user_task_recordings.recording_name``), and show that name from then on,
  so later renames no longer reach them.
- An ask they made to bring it back (services/restore_requests.py) is
  withdrawn.

A change that can end access is wrapped in a watch: take it before the change,
make the change and flush, then :meth:`ShareEndingWatch.settle`. Only the
people who could open the meeting before and cannot after are settled, so a
share that ended earlier keeps the name it had then.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models.recording import Recording
from backend.models.recording_restore_request import RecordingRestoreRequest
from backend.models.task import UserTask, UserTaskRecording
from backend.models.user import User
from backend.services.recording_access import Access, access_levels_for
from backend.services.restore_requests import withdraw_asks_of
from backend.services.user_identities import forget_cached_groups


async def _openable(
    db: AsyncSession, user: User, recording_ids: Iterable[int]
) -> set[int]:
    """Which of ``recording_ids`` ``user`` can open now."""
    ids = list(dict.fromkeys(recording_ids))
    if not ids:
        return set()
    recordings = (
        (await db.execute(select(Recording).where(Recording.id.in_(ids))))
        .scalars()
        .all()
    )
    levels = await access_levels_for(db, recordings, user)
    return {
        recording_id for recording_id, level in levels.items() if level >= Access.VIEW
    }


class ShareEndingWatch:
    """The people, and the meetings, a change may end access for."""

    def __init__(self, held: dict[int, set[int]]) -> None:
        # user id -> the meetings they could open before the change, among
        # those they hold something of: a task linking it, or an ask.
        self._held = held

    @classmethod
    async def for_recording(
        cls, db: AsyncSession, recording: Recording
    ) -> "ShareEndingWatch":
        """Before a share of ``recording`` is removed."""
        assert recording.id is not None
        user_ids = set(
            (
                await db.execute(
                    select(UserTask.user_id)
                    .join(UserTaskRecording, UserTaskRecording.task_id == UserTask.id)
                    .where(
                        UserTaskRecording.recording_id == recording.id,
                        UserTask.user_id != recording.user_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        user_ids.update(
            user_id
            for user_id in (
                await db.execute(
                    select(RecordingRestoreRequest.requested_by_id).where(
                        RecordingRestoreRequest.recording_id == recording.id
                    )
                )
            )
            .scalars()
            .all()
            if user_id is not None and user_id != recording.user_id
        )
        held: dict[int, set[int]] = {}
        for user_id in sorted(user_ids):
            user = await db.get(User, user_id)
            if user is not None and await _openable(db, user, [recording.id]):
                held[user_id] = {recording.id}
        return cls(held)

    @classmethod
    async def for_user(cls, db: AsyncSession, user: User) -> "ShareEndingWatch":
        """Before ``user``'s provider groups change at a sign-in."""
        assert user.id is not None
        linked = (
            await db.execute(
                select(UserTaskRecording.recording_id)
                .join(UserTask, UserTask.id == UserTaskRecording.task_id)
                .join(Recording, Recording.id == UserTaskRecording.recording_id)
                .where(UserTask.user_id == user.id, Recording.user_id != user.id)
            )
        ).scalars()
        asked = (
            await db.execute(
                select(RecordingRestoreRequest.recording_id).where(
                    RecordingRestoreRequest.requested_by_id == user.id
                )
            )
        ).scalars()
        openable = await _openable(db, user, [*linked, *asked])
        return cls({user.id: openable} if openable else {})

    async def settle(self, db: AsyncSession) -> None:
        """Settle everyone the change took a meeting from. The caller flushed
        the change before this and commits after it."""
        lost: dict[int, set[int]] = defaultdict(set)
        users: dict[int, User] = {}
        for user_id, recording_ids in self._held.items():
            user = await db.get(User, user_id)
            if user is None:
                continue
            users[user_id] = user
            forget_cached_groups(user)
            lost[user_id] = recording_ids - await _openable(db, user, recording_ids)
        for user_id, recording_ids in lost.items():
            for recording_id in sorted(recording_ids):
                await _remember_name(db, user_id, recording_id)
                await withdraw_asks_of(db, recording_id, users[user_id])


async def _remember_name(db: AsyncSession, user_id: int, recording_id: int) -> None:
    """Keep the meeting's current name on ``user_id``'s tasks that link it."""
    recording = await db.get(Recording, recording_id)
    if recording is None:
        return
    links = (
        (
            await db.execute(
                select(UserTaskRecording)
                .join(UserTask, UserTask.id == UserTaskRecording.task_id)
                .where(
                    UserTask.user_id == user_id,
                    UserTaskRecording.recording_id == recording_id,
                )
            )
        )
        .scalars()
        .all()
    )
    for link in links:
        link.recording_name = recording.name
        db.add(link)
