"""Healing Agent: stack trace -> root cause -> targeted fix.

Receives failing sandbox output, narrows it to the files implicated in the
traceback, and asks the (reasoning) model for SEARCH/REPLACE fixes. Only files
migrated so far (and unverified generated tests) may be edited: a failure in
step N is often caused by a subtle mistake in a dependency migrated earlier.
Baseline-verified generated tests are the behavioral contract and stay read-only.
"""

from __future__ import annotations

import logging

from ..fs import read_source, write_source
from ..ingestion.context import build_file_context
from ..llm import ask
from ..runtime import MigrationState, Runtime
from ..sandbox.runner import TestResult
from ..transforms.edits import SEARCH_REPLACE_FORMAT, EditApplyError, apply_search_replace, parse_search_replace
from .modifier import _match_path

log = logging.getLogger(__name__)

HEALER_SYSTEM = """You are a senior engineer fixing test failures introduced by a codebase migration: {migration}.

Process:
1. Read the test output and identify the ROOT CAUSE (not the symptom).
2. Decide which of the editable files must change. Tests that are not editable encode the
   required behavior: fix the source, never weaken those tests.
3. Emit minimal SEARCH/REPLACE fixes.

Start your answer with a line `DIAGNOSIS: <one sentence>` then the blocks.

Migration guidelines:
{guidelines}

{format}"""


def _editable_files(state: MigrationState) -> list[str]:
    files: list[str] = []
    for step in state["steps"][: state["current"] + 1]:
        files += step["files"] + step.get("unverified_tests", [])
    return list(dict.fromkeys(files))


def heal(rt: Runtime, state: MigrationState, result: TestResult) -> dict:
    step = state["steps"][state["current"]]
    editable = _editable_files(state)
    implicated = result.failing_files(editable)
    # tracebacks name the test and the call chain; add the step's own sources as prime suspects
    implicated += [f for f in step["files"] if f not in step.get("tests", []) and f not in implicated]
    # ...and the local modules those implicated files import
    for f in list(implicated):
        if f in rt.index.files:
            implicated += [d for d in rt.index.dependencies(f) if d in editable and d not in implicated]
    implicated = implicated[:8]

    budget = rt.settings.max_context_chars
    contexts = []
    for path in implicated:
        if path in rt.index.files:
            contexts.append(build_file_context(rt.index, path, max(4000, budget // len(implicated))))
        else:  # generated tests aren't indexed
            contexts.append(f"## File: {path}\n```\n{read_source(rt.repo / path)}\n```")

    # read-only view of the failing tests so the model sees the contract
    readonly = [t for t in result.failing_files(state_tests(state)) if t not in editable][:3]
    for t in readonly:
        contexts.append(f"## Read-only test (do NOT edit): {t}\n```\n{read_source(rt.repo / t)[:6000]}\n```")

    previous = "\n".join(f"- attempt {i + 1}: {d}" for i, d in enumerate(state.get("heal_log", [])))
    prompt = (
        f"Test command: {result.command}\nExit code: {result.exit_code}\n"
        f"Test output (tail):\n```\n{result.output[-12000:]}\n```\n\n"
        f"Editable files: {', '.join(editable)}\n"
        f"{'Previous fix attempts that did NOT work (try something different):' + chr(10) + previous + chr(10) if previous else ''}\n"
        + "\n\n".join(contexts)
    )
    system = HEALER_SYSTEM.format(migration=rt.recipe.description, guidelines=rt.recipe.guidelines,
                                  format=SEARCH_REPLACE_FORMAT)
    response = ask(rt.healer_llm, system, prompt)
    diagnosis = next((l.split(":", 1)[1].strip() for l in response.splitlines() if l.startswith("DIAGNOSIS:")),
                     "no diagnosis given")

    changed, errors = [], []
    blocks = parse_search_replace(response)
    for path in editable:
        mine = [b for b in blocks if _match_path(b.path, path)]
        if not mine:
            continue
        original = read_source(rt.repo / path)
        content = original
        try:
            for block in mine:
                content = apply_search_replace(content, block)
        except EditApplyError as exc:
            errors.append(str(exc))
            continue
        validator = rt.recipe.validate if path.endswith((".py", ".js", ".mjs", ".cjs")) else (lambda _: None)
        if (err := validator(content)):
            errors.append(f"{path}: fix rejected, {err}")
            continue
        if content != original:
            write_source(rt.repo / path, content)
            if path in rt.index.files:
                rt.index.refresh_file(path)
            changed.append(path)

    rt.logger.event("heal", step=step["id"], attempt=state.get("heal_attempts", 0) + 1, diagnosis=diagnosis,
                    changed=changed, errors=errors)
    log.info("Heal attempt: %s (changed: %s)", diagnosis, ", ".join(changed) or "nothing")
    return {"diagnosis": diagnosis, "changed": changed, "errors": errors}


def state_tests(state: MigrationState) -> list[str]:
    out = []
    for step in state["steps"][: state["current"] + 1]:
        out.extend(step.get("tests", []))
        out.extend(step.get("generated_tests", []))
    return out
