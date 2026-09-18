"""Code Modifier Agent: hybrid rewriting.

1. Deterministic AST codemods (Tree-Sitter / LibCST) do the mechanical work.
2. The LLM reviews the codemod output with minimal AST-boundary context and
   emits targeted SEARCH/REPLACE edits for what rules cannot express.
3. Every result is syntax-validated; invalid LLM edits are retried with the
   error, then discarded (the codemod output is kept).
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from ..fs import read_source, write_source
from ..ingestion.context import build_file_context
from ..llm import ask
from ..runtime import Runtime, StepState
from ..transforms.edits import SEARCH_REPLACE_FORMAT, EditApplyError, apply_search_replace, parse_search_replace

log = logging.getLogger(__name__)

MODIFIER_SYSTEM = """You are an expert software engineer performing a mechanical codebase migration: {migration}.
Deterministic AST codemods have ALREADY been applied to the file you are given. Your job is to
finish the migration of THIS FILE ONLY with minimal, surgical edits.

Migration guidelines:
{guidelines}

Constraints:
- Preserve behavior, public API, comments and formatting. No drive-by refactors.
- Keep the file compatible with the interfaces of its imports and its callers (shown as signatures).
- Only edit the target file path.

{format}"""


@dataclass
class FileChange:
    path: str
    codemod_changed: bool = False
    llm_edits: int = 0
    valid: bool = True
    error: str = ""
    notes: list[str] = field(default_factory=list)


def _match_path(block_path: str, target: str) -> bool:
    block_path = block_path.replace("\\", "/").lstrip("./")
    return block_path == target or target.endswith("/" + block_path) or block_path.endswith(target)


def apply_llm_edits(response: str, path: str, content: str) -> tuple[str, int]:
    """Apply SEARCH/REPLACE blocks addressed to ``path``; raises EditApplyError."""
    if response.strip().startswith("NO_CHANGES"):
        return content, 0
    blocks = [b for b in parse_search_replace(response) if _match_path(b.path, path)]
    for block in blocks:
        content = apply_search_replace(content, block)
    return content, len(blocks)


def migrate_file(rt: Runtime, path: str, step: StepState, global_notes: str = "") -> FileChange:
    change = FileChange(path=path)
    abs_path = rt.repo / path
    original = read_source(abs_path)

    content = original
    for codemod in rt.recipe.codemods:
        try:
            content = codemod(path, content, rt.index)
        except Exception as exc:  # a crashing rule must not abort the run
            change.notes.append(f"codemod {codemod.__name__} failed: {exc}")
            log.warning("Codemod %s failed on %s: %s", codemod.__name__, path, exc)
    change.codemod_changed = content != original

    if rt.llm is not None:
        system = MODIFIER_SYSTEM.format(
            migration=rt.recipe.description,
            guidelines=rt.recipe.guidelines + (f"\n- {rt.options.extra_instructions}" if rt.options.extra_instructions else ""),
            format=SEARCH_REPLACE_FORMAT,
        )
        notes = "\n".join(n for n in (global_notes, step.get("notes", "")) if n)
        base_prompt = (
            f"{'Planner notes: ' + notes + chr(10) + chr(10) if notes else ''}"
            f"{build_file_context(rt.index, path, rt.settings.max_context_chars, source=content)}\n\n"
            f"Emit SEARCH/REPLACE blocks for {path}, or NO_CHANGES if the migration of this file is complete."
        )
        prompt, candidate = base_prompt, content
        for attempt in range(3):
            response = ask(rt.llm, system, prompt)
            try:
                candidate, n_edits = apply_llm_edits(response, path, content)
                error = rt.recipe.validate(candidate)
            except EditApplyError as exc:
                error = str(exc)
                n_edits = 0
            if not error:
                content, change.llm_edits = candidate, n_edits
                break
            log.info("LLM edit for %s rejected (attempt %d): %s", path, attempt + 1, error)
            prompt = (f"{base_prompt}\n\nYour previous answer could not be applied:\n{error}\n"
                      f"Previous answer:\n{response[:4000]}\n\nTry again against the CURRENT file content above.")
        else:
            change.notes.append("LLM edits discarded after 3 invalid attempts")

    if (error := rt.recipe.validate(content)):
        change.valid, change.error = False, error
    if content != original:
        write_source(abs_path, content)
        rt.index.refresh_file(path)
    return change


def migrate_step(rt: Runtime, step: StepState, global_notes: str = "") -> list[FileChange]:
    files = step["files"]
    workers = max(1, min(rt.options.max_workers, len(files))) if rt.llm is not None else 1
    with ThreadPoolExecutor(max_workers=workers) as pool:
        changes = list(pool.map(lambda f: migrate_file(rt, f, step, global_notes), files))
    for c in changes:
        rt.logger.event("modify", step=step["id"], file=c.path, codemod=c.codemod_changed, llm_edits=c.llm_edits,
                        valid=c.valid, error=c.error, notes=c.notes)
    return changes
