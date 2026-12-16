"""The fenced code blocks in a Markdown text.

What is inside one is shown as it is written, so a heading there is no heading
and a marker there places nothing. A block nobody closed, as in an answer cut
off partway, runs to the end of the list item or quote it is in, or else of
the whole text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional, Sequence

from backend.utils.capture_markers import heading_level

_QUOTE = re.compile(r" {0,3}> ?")
_LIST_ITEM = re.compile(r" {0,3}(?:[-*+]|\d{1,9}[.)])(?: {1,4}(?=[^ ])| |$)")
_RULE = re.compile(r" {0,3}([-*_]) *(?:\1 *){2,}$")
_FENCE = re.compile(r" {0,3}(`{3,}(?=[^`]*$)|~{3,})")
# How an open quote is kept among the list items, which are kept by their indent.
_IN_QUOTE = 0
# Quotes and list items one line may open, so a long run of marks stays quick.
_MAX_OPENED = 10


@dataclass(frozen=True)
class FencedBlock:
    """A block, from the line that opens it to the last line inside it.

    ``closed`` says that last line is the fence that closes it. ``closing`` is
    the line to add before text that should follow the block, for one left
    open that only a fence can end.
    """

    first: int
    last: int
    closed: bool = False
    closing: Optional[str] = None


def fenced_blocks(lines: Sequence[str]) -> list[FencedBlock]:
    """The fenced code blocks of a text, in order."""
    blocks: list[FencedBlock] = []
    containers: list[int] = []
    fence, first, in_paragraph = "", 0, False
    for index, line in enumerate(lines):
        rest, depth = _inside(line.expandtabs(4), containers)
        if fence and depth == len(containers):
            if _closes(rest, fence):
                blocks.append(FencedBlock(first, index, closed=True))
                fence = ""
            continue
        if fence:
            blocks.append(FencedBlock(first, index - 1))
        opened, rest = _opened(rest)
        # A paragraph's text may go on without the indent or ">" of its first line.
        goes_on = in_paragraph and not opened and _is_paragraph(rest)
        if not goes_on:
            containers = containers[:depth] + opened
        match = _FENCE.match(rest)
        fence, first = (match.group(1), index) if match else ("", 0)
        in_paragraph = _is_paragraph(rest)
    if fence:
        closing = None if containers else fence
        blocks.append(FencedBlock(first, len(lines) - 1, closing=closing))
    return blocks


def _inside(line: str, containers: Sequence[int]) -> tuple[str, int]:
    """The line within the open quotes and list items, and how many it is in."""
    for depth, container in enumerate(containers):
        if container == _IN_QUOTE:
            match = _QUOTE.match(line)
            if match is None:
                return line, depth
            line = line[match.end() :]
        elif line.strip() and not line.startswith(" " * container):
            return line, depth
        else:
            line = line[container:]
    return line, len(containers)


def _opened(line: str) -> tuple[list[int], str]:
    """The quotes and list items a line opens, and the text after their marks."""
    opened: list[int] = []
    while len(opened) < _MAX_OPENED:
        if quote := _QUOTE.match(line):
            opened.append(_IN_QUOTE)
            line = line[quote.end() :]
        elif (item := _LIST_ITEM.match(line)) and not _RULE.match(line):
            opened.append(item.end() + (not item.group().endswith(" ")))
            line = line[item.end() :]
        else:
            break
    return opened, line


def _is_paragraph(text: str) -> bool:
    return bool(text.strip()) and not (
        _FENCE.match(text) or _RULE.match(text) or heading_level(text)
    )


def _closes(text: str, fence: str) -> bool:
    written = text.strip()
    return (
        len(text) - len(text.lstrip()) < 4
        and len(written) >= len(fence)
        and not written.strip(fence[0])
    )
