"""Planner Agent: dependency-ordered migration DAG -> reviewable steps.

Ordering is deterministic (topological layers of the import graph); the LLM
only names the steps and adds migration notes, so a bad completion can never
produce an invalid order.
"""

from __future__ import annotations

import json
import logging
import posixpath

from ..llm import ask, extract_json
from ..runtime import Runtime, StepState

log = logging.getLogger(__name__)

GENERATED_DIR_MARKER = "migration_generated"

PLANNER_SYSTEM = """You are a principal engineer planning an incremental codebase migration.
You receive migration steps that are already in a valid dependency order (leaf modules first).
Do NOT reorder, merge, or split steps and do NOT move files between steps.
For each step, provide a short PR-style name and concise migration notes: which risky
constructs to watch for in those specific files and what callers depend on.
Return JSON only: {"steps": [{"id": <int>, "name": "<max 8 words>", "notes": "<max 80 words>"}], "global_notes": "<max 120 words>"}"""


def _layer_label(files: list[str], position: int, total: int) -> str:
    dirs = sorted({posixpath.dirname(f) or "root" for f in files})
    if position == 0:
        kind = "Leaf utilities"
    elif position == total - 1:
        kind = "Entry points"
    else:
        kind = "Core modules"
    return f"{kind}: {', '.join(dirs[:3])}{' ...' if len(dirs) > 3 else ''}"


def build_steps(rt: Runtime) -> list[StepState]:
    index, recipe = rt.index, rt.recipe
    candidates = [
        f for f, info in index.files.items()
        if info.language == recipe.language and GENERATED_DIR_MARKER not in f
        and (rt.options.only_files is None or f in rt.options.only_files)
    ]
    tests = [f for f in candidates if index.files[f].is_test]
    sources = [f for f in candidates if f not in tests]

    layers = index.migration_layers(sources) if sources else []
    chunk = max(1, rt.settings.max_files_per_step)
    grouped: list[list[str]] = []
    for layer in layers:
        grouped.extend(layer[i:i + chunk] for i in range(0, len(layer), chunk))

    step_of = {f: i for i, files in enumerate(grouped) for f in files}
    test_assignment: dict[int, list[str]] = {}
    for t in tests:
        deps = [step_of[d] for d in index.dependencies(t) if d in step_of]
        if deps:
            target = max(deps)
        elif posixpath.basename(t) == "conftest.py":
            target = 0  # fixtures are needed from the first step on
        else:
            target = max(len(grouped) - 1, 0)
        test_assignment.setdefault(target, []).append(t)
    if tests and not grouped:
        grouped = [[]]

    steps: list[StepState] = []
    for i, files in enumerate(grouped):
        step_tests = sorted(test_assignment.get(i, []))
        steps.append(StepState(
            id=i + 1,
            name=_layer_label(files or step_tests, i, len(grouped)),
            notes="",
            files=files + step_tests,
            tests=step_tests,
            generated_tests=[],
            unverified_tests=[],
            status="pending",
            heal_attempts=0,
        ))
    return steps


def describe_steps(rt: Runtime, steps: list[StepState]) -> str:
    lines = []
    for step in steps:
        lines.append(f"Step {step['id']}:")
        for f in step["files"]:
            info = rt.index.files[f]
            syms = ", ".join(s.name for s in info.public_symbols[:12])
            deps = ", ".join(rt.index.dependencies(f)[:8])
            lines.append(f"  - {f} ({info.loc} lines){' [test]' if info.is_test else ''}; defines: {syms or '-'}; imports: {deps or '-'}")
    return "\n".join(lines)


def plan(rt: Runtime) -> tuple[list[StepState], str]:
    steps = build_steps(rt)
    global_notes = ""
    llm = rt.reasoning_llm or rt.llm
    if llm is None or not steps:
        return steps, global_notes
    prompt = (
        f"Migration: {rt.recipe.description}\n"
        f"Additional instructions from the user: {rt.options.extra_instructions or '(none)'}\n\n"
        f"Ordered steps:\n{describe_steps(rt, steps)}"
    )
    try:
        data = extract_json(ask(llm, PLANNER_SYSTEM, prompt))
        by_id = {int(s["id"]): s for s in data.get("steps", []) if "id" in s}
        for step in steps:
            if enriched := by_id.get(step["id"]):
                step["name"] = str(enriched.get("name") or step["name"])[:80]
                step["notes"] = str(enriched.get("notes") or "")
        global_notes = str(data.get("global_notes") or "")
    except Exception as exc:  # the deterministic plan is still valid
        log.warning("Planner LLM enrichment failed, using deterministic names: %s", exc)
    rt.logger.event("plan", steps=json.loads(json.dumps(steps)), global_notes=global_notes)
    return steps, global_notes
