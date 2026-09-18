"""Edit primitives: byte-range rewrites and LLM SEARCH/REPLACE blocks.

LLMs never rewrite whole files here. They emit targeted SEARCH/REPLACE blocks,
which keeps comments/formatting intact and makes diffs reviewable.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass
class ByteEdit:
    start: int
    end: int
    replacement: bytes


def apply_byte_edits(source: bytes, edits: list[ByteEdit]) -> bytes:
    """Apply non-overlapping edits (outermost wins when they overlap)."""
    edits = sorted(edits, key=lambda e: (e.start, -e.end))
    kept: list[ByteEdit] = []
    for e in edits:
        if kept and e.start < kept[-1].end:
            continue
        kept.append(e)
    out, cursor = [], 0
    for e in kept:
        out.append(source[cursor:e.start])
        out.append(e.replacement)
        cursor = e.end
    out.append(source[cursor:])
    return b"".join(out)


@dataclass
class SearchReplace:
    path: str
    search: str
    replace: str


_BLOCK_RE = re.compile(
    r"^(?P<path>[^\n`<>=]+?)\s*\n(?:```[\w+-]*\n)?<<<<<<< SEARCH\n(?P<search>.*?)\n?=======\n(?P<replace>.*?)\n?>>>>>>> REPLACE",
    re.DOTALL | re.MULTILINE,
)

SEARCH_REPLACE_FORMAT = """\
Respond ONLY with SEARCH/REPLACE blocks in exactly this format (one block per change):

path/to/file.ext
<<<<<<< SEARCH
exact lines copied from the current file
=======
replacement lines
>>>>>>> REPLACE

Rules:
- The SEARCH section must match the current file content exactly, including indentation.
- Include just enough surrounding lines to make each SEARCH section unique.
- To create a new file, use an empty SEARCH section.
- If no changes are needed, respond with exactly: NO_CHANGES
"""


def parse_search_replace(text: str) -> list[SearchReplace]:
    blocks = []
    for m in _BLOCK_RE.finditer(text):
        path = m.group("path").strip().strip("`*# ").removeprefix("File:").strip()
        blocks.append(SearchReplace(path=path, search=m.group("search"), replace=m.group("replace")))
    return blocks


class EditApplyError(ValueError):
    pass


def _fuzzy_find(content: str, search: str) -> tuple[int, int] | None:
    """Locate ``search`` ignoring trailing whitespace and uniform indentation drift."""
    lines = content.splitlines(keepends=True)
    needle = [l.strip() for l in search.splitlines()]
    while needle and not needle[-1]:
        needle.pop()
    while needle and not needle[0]:
        needle.pop(0)
    if not needle:
        return None
    n = len(needle)
    for i in range(len(lines) - n + 1):
        if [l.strip() for l in lines[i:i + n]] == needle:
            start = sum(len(l) for l in lines[:i])
            end = start + sum(len(l) for l in lines[i:i + n])
            return start, end
    return None


def apply_search_replace(content: str, block: SearchReplace) -> str:
    if not block.search.strip():
        return block.replace if not content.strip() else content.rstrip("\n") + "\n" + block.replace + "\n"
    count = content.count(block.search)
    if count == 1:
        return content.replace(block.search, block.replace, 1)
    if count > 1:
        raise EditApplyError(f"SEARCH block matches {count} locations in {block.path}; add more context")
    span = _fuzzy_find(content, block.search)
    if span is None:
        raise EditApplyError(f"SEARCH block not found in {block.path}:\n{block.search[:400]}")
    start, end = span
    replacement = block.replace
    if content[start:end].endswith("\n") and not replacement.endswith("\n"):
        replacement += "\n"
    return content[:start] + replacement + content[end:]
