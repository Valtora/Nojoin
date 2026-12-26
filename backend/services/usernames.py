"""The rules a new or changed username meets, and the claim that keeps it unique.

People pick each other by username when they share a meeting, so two accounts
may not have names that read the same: a new name holds no invisible
character, and it is refused when an account already has it in other capitals.
Names stored before these rules stay as they are. Sign-in matches them as
stored, and an edit that leaves the name alone never checks it.
"""

from __future__ import annotations

import re
import secrets
import unicodedata

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from backend.models.user import User

USERNAME_MAX_LENGTH = 64

USERNAME_EMPTY_DETAIL = "Enter a username."
USERNAME_TOO_LONG_DETAIL = (
    f"A username can have at most {USERNAME_MAX_LENGTH} characters."
)
USERNAME_INVISIBLE_DETAIL = (
    "The username contains a hidden character. Some emoji, half-spaces, line breaks "
    "and pasted text add one. Type the name again without emoji, using ordinary spaces."
)
USERNAME_TAKEN_DETAIL = (
    "That username is taken. Capital letters do not make a username different."
)

# Outside the int4 range on purpose, as FIRST_RUN_SETUP_ADVISORY_LOCK_ID is:
# the hashtext() keys other routes lock on can never take this value.
USERNAME_ADVISORY_LOCK_ID = 724_118_305_264_909_174

# Blank characters that Unicode classes as letters, marks or symbols: joiners,
# fillers, variation selectors and the empty Braille pattern. The rest are the
# control, format, private and unassigned categories below.
_BLANK_CHARACTERS = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164"
    "\ufe00-\ufe0f\uffa0\U000e0100-\U000e01ef]"
)


def _is_invisible(character: str) -> bool:
    category = unicodedata.category(character)
    return (
        category.startswith("C")
        or category in ("Zl", "Zp")
        or _BLANK_CHARACTERS.match(character) is not None
    )


def stored_form(typed: str) -> str:
    """``typed`` as a new username is stored: trimmed, composed, single spaces."""
    return re.sub(" {2,}", " ", unicodedata.normalize("NFC", typed.strip()))


def _comparison_key(username: str) -> str:
    """What two usernames share when they read the same.

    Compatibility forms such as full-width letters fold together too. Letters
    of different alphabets that look alike do not.
    """
    compatible = unicodedata.normalize("NFKC", username)
    visible = "".join(c for c in compatible if not _is_invisible(c))
    return " ".join(unicodedata.normalize("NFKC", visible.casefold()).split())


def valid_username(typed: str) -> str:
    """The name to store for ``typed``, or 400 with the rule it breaks.

    Whether the name is free is for ``claim_username``.
    """
    username = stored_form(typed)
    if not username:
        raise HTTPException(status_code=400, detail=USERNAME_EMPTY_DETAIL)
    if any(
        _is_invisible(c) or (c != " " and unicodedata.category(c) == "Zs")
        for c in username
    ):
        raise HTTPException(status_code=400, detail=USERNAME_INVISIBLE_DETAIL)
    if len(username) > USERNAME_MAX_LENGTH:
        raise HTTPException(status_code=400, detail=USERNAME_TOO_LONG_DETAIL)
    return username


async def lock_usernames(db: AsyncSession) -> None:
    """Hold every username still until this transaction ends.

    A second request that takes a name waits here, and then reads the name the
    first one took. A unique index would fail to build on an installation that
    already holds two names differing only in capitals, so this lock is what
    keeps another pair from being made.

    Claiming a name takes the lock by itself. A request that also locks
    account or invitation rows takes it before them, so that two requests never
    wait for each other. Other databases run only in tests, one request at a
    time, and take no lock.
    """
    if db.get_bind().dialect.name != "postgresql":
        return
    await db.execute(
        text("SELECT pg_advisory_xact_lock(:lock_id)"),
        {"lock_id": USERNAME_ADVISORY_LOCK_ID},
    )


async def _taken_keys(
    db: AsyncSession, *, except_user_id: int | None = None
) -> set[str]:
    """The comparison key of every other account's name, held still."""
    await lock_usernames(db)
    rows = (await db.execute(select(User.id, User.username))).all()
    return {
        _comparison_key(username)
        for user_id, username in rows
        if user_id != except_user_id
    }


async def claim_username(
    db: AsyncSession, typed: str, *, user_id: int | None = None
) -> str:
    """The name to store for ``typed``, free until this transaction ends.

    Raises 400 with the reason when the rules refuse it or another account has
    it. ``user_id`` is the account being renamed, whose own name does not count.
    """
    username = valid_username(typed)
    if _comparison_key(username) in await _taken_keys(db, except_user_id=user_id):
        raise HTTPException(status_code=400, detail=USERNAME_TAKEN_DETAIL)
    return username


async def claim_free_username(db: AsyncSession, base: str) -> str:
    """``base``, or ``base-2`` and so on, free until this transaction ends.

    For a name nobody typed, so nobody can be asked for another. ``base``
    already meets the rules and leaves room for the suffix.
    """
    taken = await _taken_keys(db)
    candidate = base
    for suffix in range(2, 1000):
        if _comparison_key(candidate) not in taken:
            return candidate
        candidate = f"{base}-{suffix}"
    return f"{base[: USERNAME_MAX_LENGTH - 9]}-{secrets.token_hex(4)}"
