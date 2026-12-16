"""Finding the fenced code blocks of notes as a Markdown parser does."""

from __future__ import annotations

import pytest
from markdown_it import MarkdownIt

from backend.utils.markdown_fences import fenced_blocks


@pytest.mark.parametrize(
    ("text", "blocks"),
    [
        pytest.param("Text.\n\n# Heading", [], id="none"),
        pytest.param("A\n```py\nx\n```\nB", [(1, 3, None)], id="closed"),
        pytest.param("```\nx\n\n# y", [(0, 3, "```")], id="left open"),
        pytest.param("~~~~\n```\n~~~\nx", [(0, 3, "~~~~")], id="only its own closes"),
        pytest.param("```\nx\n``` y\n````", [(0, 3, None)], id="a longer one closes"),
        pytest.param("```a`b```\nx", [], id="code within a line"),
        pytest.param("Text\n    ```\nx", [], id="indented too far"),
        pytest.param("- a\n\n  ```\n  x\n\nB", [(2, 4, None)], id="ends with its item"),
        pytest.param("- ```\n  x", [(0, 1, None)], id="open on an item's own line"),
        pytest.param("- a\n  - b\n\n    ```\n    x\n  c", [(3, 4, None)], id="nested"),
        pytest.param("1. a\n\n```\nx", [(2, 3, "```")], id="after a list"),
        pytest.param("> ```\n> x\nB", [(0, 1, None)], id="ends with its quote"),
        pytest.param("- - -\n  ```\nx", [(1, 2, "```")], id="after a rule"),
        pytest.param("- a\nb\n  ```\nc", [(2, 2, None)], id="in an item that goes on"),
    ],
)
def test_the_code_blocks_are_those_a_markdown_parser_finds(text, blocks):
    found = fenced_blocks(text.split("\n"))
    assert [(each.first, each.last, each.closing) for each in found] == blocks

    tokens = MarkdownIt().parse(text)
    assert [each.first for each in found] == [
        token.map[0] for token in tokens if token.type == "fence" and token.map
    ]
    # What is added after the text, once it is closed, is no part of a block.
    closing = found[-1].closing if found else None
    tokens = MarkdownIt().parse("\n".join([text, closing or "", "", "After"]))
    assert tokens[-2].content == "After"


def test_a_long_run_of_marks_stays_quick():
    for line in (">" * 50_000, "- " * 25_000 + "x", "* " * 25_000, "`" * 50_000):
        assert len(fenced_blocks([line, "```", "x", "```"])) == 1
