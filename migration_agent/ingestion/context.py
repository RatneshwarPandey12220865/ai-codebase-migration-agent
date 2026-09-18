"""AST boundary context truncation.

Instead of dumping whole folders into the prompt, give the LLM only:
  1. the target file,
  2. signatures of the symbols it uses from files it imports,
  3. signatures of the functions in other files that call into it.
"""

from __future__ import annotations

from .graph import RepoIndex


def _fence(language: str) -> str:
    return "python" if language == "python" else "javascript"


def build_file_context(index: RepoIndex, rel: str, max_chars: int = 24_000, source: str | None = None) -> str:
    info = index.files[rel]
    source = source if source is not None else (index.root / rel).read_text(encoding="utf-8", errors="replace")
    used_names = set().union(*(s.references for s in info.symbols)) if info.symbols else set()
    used_names |= {n for ref in info.imports for n in ref.names}
    used_names |= set(source.replace(".", " ").replace("(", " ").split())  # cheap module-level fallback

    sections: list[str] = []

    dep_lines: list[str] = []
    for dep in index.dependencies(rel):
        dep_info = index.files[dep]
        sigs = [s for s in dep_info.symbols if s.name in used_names or (s.parent and s.parent in used_names)]
        sigs = sigs or dep_info.public_symbols
        if sigs:
            dep_lines.append(f"# {dep}")
            dep_lines.extend(f"    {s.signature}" for s in sigs[:40])
    if dep_lines:
        sections.append("## Interfaces imported by this file (signatures only)\n" + "\n".join(dep_lines))

    defined = {s.name for s in info.symbols}
    caller_lines: list[str] = []
    for caller in index.dependents(rel):
        caller_info = index.files[caller]
        hits = [s for s in caller_info.symbols if s.references & defined]
        if hits:
            caller_lines.append(f"# {caller}")
            caller_lines.extend(f"    {s.signature}  # uses: {', '.join(sorted(s.references & defined))}" for s in hits[:20])
        else:
            caller_lines.append(f"# {caller} (imports this module at module level)")
    if caller_lines:
        sections.append("## Direct callers of this file (must keep working)\n" + "\n".join(caller_lines))

    header = f"## Target file: {rel}\n```{_fence(info.language)}\n{source}\n```"
    budget = max_chars - len(header)
    extra = ""
    for section in sections:
        if len(extra) + len(section) + 2 > budget:
            section = section[: max(0, budget - len(extra) - 40)] + "\n... (truncated)"
        extra += "\n\n" + section
        if len(extra) >= budget:
            break
    return header + extra
