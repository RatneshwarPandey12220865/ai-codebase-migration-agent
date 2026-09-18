"""File IO that preserves line endings (no CRLF <-> LF churn in diffs)."""

from __future__ import annotations

from pathlib import Path


def read_source(path: Path) -> str:
    with open(path, encoding="utf-8", errors="replace", newline="") as fh:
        return fh.read()


def write_source(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(content)
