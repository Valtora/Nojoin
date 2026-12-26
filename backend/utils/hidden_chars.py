"""Leaving out characters nobody would see, from text a person is asked to approve.

A model writes the notes Meeting Chat proposes, and an assistant the calendar
mail that waits for approval. What a person reads before they agree has to be
what is saved or sent, so characters that show nothing, or that reorder the
text around them, are taken out when the request is made.
"""

from __future__ import annotations

import re

# Characters that show nothing: those Unicode lists as such
# (Default_Ignorable_Code_Point), its annotation marks, and the control
# characters other than tab and newline.
_UNSEEN = (
    r"\x00-\x08\x0b-\x1f\x7f-\x9f\xad\u034f\u061c\u115f\u1160\u17b4\u17b5"
    r"\u180b-\u180f\u200b-\u200f\u202a-\u202e\u2060-\u206f\u3164\ufe00-\ufe0f"
    r"\ufeff\uffa0\ufff0-\ufffb\U0001bca0-\U0001bca3\U0001d173-\U0001d17a"
    r"\U000e0000-\U000e0fff"
)
# What a character that does show may carry: one variation selector, then one
# joiner. Emoji are built with both, and Persian and Hindi are spelt with the
# joiners. The letters A to Z need neither.
_CARRIED = r"[\u180b-\u180d\ufe00-\ufe0f\U000e0100-\U000e01ef]?[\u200c\u200d]?"
# The flags of England, Scotland and Wales: a black flag, then the region's code
# in tag characters. No other use of those characters is kept.
_REGION_FLAG = "\U0001f3f4(?:{})\U000e007f".format(
    "|".join(
        "".join(chr(0xE0000 + ord(letter)) for letter in code)
        for code in ("gbeng", "gbsct", "gbwls")
    )
)
_HIDDEN = re.compile(rf"({_REGION_FLAG}|[^\sA-Za-z{_UNSEEN}]{_CARRIED})|[{_UNSEEN}]")
_ANY_UNSEEN = re.compile(rf"[{_UNSEEN}]")


def without_hidden(text: str) -> str:
    """``text`` as it reads; emoji, Persian and Hindi keep the marks they need."""
    return _HIDDEN.sub(r"\1", text)


def app_name(stored: str | None) -> str | None:
    """A connected app's name as it reads, or None if it has none.

    An app chooses the name itself. Before 4.3.0 it was stored as sent, and
    copied like that into the calendar writes and the requests that wait.
    """
    return without_hidden(stored or "").strip() or None


def without_unseen(text: str) -> str:
    """An address or a link, where no such character has a place at all."""
    return _ANY_UNSEEN.sub("", text)
