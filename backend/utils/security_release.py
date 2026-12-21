"""Whether a release's notes mark it as a security release.

A release is marked by the heading ``SECURITY_HEADING`` in the body of its
GitHub release, so the people reading the notes and the app see the same mark.
``backend.api.services.release_service`` reads published bodies with it, and
``scripts/validate_docs.py`` checks the template the next body is written in.
Standard library only, since the docs check runs with nothing installed.
"""

from __future__ import annotations

import re

SECURITY_HEADING = "### Security update"

_COMMENT_OPEN_RE = re.compile(r"^ {0,3}<!--")
# The info string after a backtick fence holds no backtick; one that does is an
# inline code span at the start of a paragraph.
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}(?=[^`]*$)|~{3,})")


def _closes_fence(line: str, fence: str) -> bool:
    return re.match(rf"^ {{0,3}}{fence[0]}{{{len(fence)},}}\s*$", line) is not None


def lines_outside_comments_and_code(markdown: str) -> list[str]:
    """The lines GitHub reads as Markdown: no HTML comments, no fenced code.

    A comment counts only where it starts a line, as in CommonMark. Text that
    mentions ``<!--`` mid-sentence must not hide the headings after it.
    """
    kept: list[str] = []
    fence: str | None = None
    in_comment = False
    for line in markdown.splitlines():
        if fence is not None:
            if _closes_fence(line, fence):
                fence = None
            continue
        rest = line
        if not in_comment and (comment := _COMMENT_OPEN_RE.match(line)):
            in_comment = True
            rest = line[comment.end() :]
        if in_comment:
            in_comment = "-->" not in rest
            continue
        if opening := _FENCE_OPEN_RE.match(line):
            fence = opening.group(1)
            continue
        kept.append(line)
    return kept


def marks_security_update(body: str | None) -> bool:
    """Whether a release body has the security heading, written exactly."""
    return any(
        line.rstrip() == SECURITY_HEADING
        for line in lines_outside_comments_and_code(body or "")
    )
