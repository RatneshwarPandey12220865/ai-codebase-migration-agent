"""Dry-run previews: what the deterministic half of a migration would change.

`codemigrate preview` runs a recipe's codemods in memory, in dependency order,
and reports a unified diff per file plus which files still need the LLM. It
needs no API key, no Docker and no git, and it never writes to the repo, so it
is the quickest way to see the agent work on an unfamiliar codebase.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field

from .fs import read_source
from .ingestion.graph import RepoIndex
from .transforms.recipes import Recipe


@dataclass
class FilePreview:
    path: str
    layer: int
    original: str
    migrated: str
    error: str | None = None  # codemod crash or post-codemod syntax error
    notes: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return self.migrated != self.original

    @property
    def needs_llm(self) -> bool:
        return self.error is not None or bool(self.notes)

    def diff(self) -> str:
        return "".join(
            difflib.unified_diff(
                self.original.splitlines(keepends=True),
                self.migrated.splitlines(keepends=True),
                fromfile=f"a/{self.path}",
                tofile=f"b/{self.path}",
            )
        )

    def line_counts(self) -> tuple[int, int]:
        added = removed = 0
        for line in self.diff().splitlines():
            if line.startswith("+") and not line.startswith("+++"):
                added += 1
            elif line.startswith("-") and not line.startswith("---"):
                removed += 1
        return added, removed


# Patterns codemods deliberately leave alone because fixing them safely needs
# judgement. Each hit is a hint that the LLM pass (or a human) has work to do.
_RESIDUAL_HINTS: dict[str, list[tuple[re.Pattern[str], str]]] = {
    "python": [
        (re.compile(r"(?<![/\w])\w[\w\.\)\]]*\s*/\s*(?:len\(|\d)"), "`/` may need to become `//` (integer division)"),
        (re.compile(r"\.(?:keys|values|items)\(\)\s*\["), "dict view is indexed; wrap in list()"),
        (re.compile(r"\burllib2\b|\burlparse\b"), "urllib2/urlparse moved to urllib.request/urllib.parse"),
        (re.compile(r"\bcmp\s*="), "`cmp=` sort argument needs functools.cmp_to_key"),
    ],
    "javascript": [
        (re.compile(r"\brequire\s*\("), "remaining require() call"),
        (re.compile(r"\bmodule\.exports\b|\bexports\.\w+\s*="), "remaining CommonJS export"),
        (re.compile(r"\b__dirname\b|\b__filename\b"), "__dirname/__filename need import.meta.url"),
    ],
}


_COMMENT_MARKER = {"python": "#", "javascript": "//"}


def residual_hints(source: str, language: str) -> list[str]:
    hints: list[str] = []
    marker = _COMMENT_MARKER.get(language)
    for pattern, message in _RESIDUAL_HINTS.get(language, []):
        for match in pattern.finditer(source):
            line_start = source.rfind("\n", 0, match.start()) + 1
            if marker and marker in source[line_start:match.start()]:
                continue  # inside a trailing comment
            line = source.count("\n", 0, match.start()) + 1
            hints.append(f"line {line}: {message}")
    return hints


def preview_codemods(index: RepoIndex, recipe: Recipe, files: list[str] | None = None) -> list[FilePreview]:
    """Apply the recipe's codemods in memory, leaves first. Nothing is written."""
    wanted = set(files) if files else None
    results: list[FilePreview] = []
    for layer_no, layer in enumerate(index.migration_layers(), 1):
        for rel in layer:
            info = index.files[rel]
            if info.language != recipe.language or (wanted is not None and rel not in wanted):
                continue
            original = read_source(index.root / rel)
            preview = FilePreview(path=rel, layer=layer_no, original=original, migrated=original)
            content = original
            for codemod in recipe.codemods:
                try:
                    content = codemod(rel, content, index)
                except Exception as exc:  # a codemod bug must not abort the whole preview
                    preview.error = f"codemod {codemod.__name__} failed: {exc}"
                    break
            preview.migrated = content
            if preview.error is None and (syntax := recipe.validate(content)):
                preview.error = syntax
            preview.notes = residual_hints(content, recipe.language)
            results.append(preview)
    return results


def to_patch(previews: list[FilePreview]) -> str:
    return "".join(p.diff() for p in previews if p.changed)


def to_mermaid(index: RepoIndex) -> str:
    """Dependency graph as Mermaid, one subgraph per migration layer."""
    ids = {rel: f"f{i}" for i, rel in enumerate(sorted(index.files))}
    lines = ["flowchart BT"]
    for layer_no, layer in enumerate(index.migration_layers(), 1):
        lines.append(f'    subgraph L{layer_no}["Layer {layer_no}"]')
        for rel in layer:
            lines.append(f'        {ids[rel]}["{rel}"]')
        lines.append("    end")
    for src, dst in sorted(index.graph.edges):
        lines.append(f"    {ids[src]} --> {ids[dst]}")
    return "\n".join(lines) + "\n"
