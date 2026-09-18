"""Test Runner: decides what to run for a step and executes it in the sandbox."""

from __future__ import annotations

import posixpath
import shlex

from ..runtime import MigrationState, Runtime
from ..sandbox.runner import TestResult


def tests_for_current_step(state: MigrationState) -> list[str]:
    """Legacy tests migrated so far + generated baseline tests so far.

    Tests belonging to later steps are excluded: they still use legacy syntax.
    """
    steps = state["steps"][: state["current"] + 1]
    tests: list[str] = []
    for step in steps:
        if step["status"] in ("failed", "skipped") and step is not steps[-1]:
            continue
        tests.extend(step.get("tests", []))
        tests.extend(step.get("generated_tests", []))
    return list(dict.fromkeys(tests))


def _python_module(path: str) -> str | None:
    if not path.endswith(".py"):
        return None
    mod = path[:-3].replace("/", ".")
    return mod[: -len(".__init__")] if mod.endswith(".__init__") else mod


def smoke_command(rt: Runtime, files: list[str]) -> str:
    """Fallback when a step has no tests: import (Python) / syntax-check (JS) its files."""
    if rt.recipe.language == "python":
        modules = [m for m in map(_python_module, files) if m and "-" not in m]
        code = "import importlib,sys; sys.path.insert(0,'.'); [importlib.import_module(m) for m in %r]; print('smoke ok')" % modules
        return f"python -c {shlex.quote(code)}"
    return " && ".join(f"node --check {shlex.quote(f)}" for f in files) or "true"


def build_test_command(rt: Runtime, tests: list[str], template: str | None = None) -> str:
    template = template or rt.recipe.test_command
    command = template.format(tests=" ".join(shlex.quote(t) for t in tests))
    if rt.settings.sandbox_network:  # dependency installs need network
        if rt.recipe.language == "python" and (rt.repo / "requirements.txt").exists():
            command = f"pip install -q -r requirements.txt && {command}"
        elif rt.recipe.language == "javascript" and (rt.repo / "package.json").exists():
            command = f"npm install --silent --no-audit --no-fund && {command}"
    return command


def run_step_tests(rt: Runtime, state: MigrationState) -> TestResult:
    step = state["steps"][state["current"]]
    tests = [t for t in tests_for_current_step(state) if (rt.repo / t).exists()]
    if tests:
        command = build_test_command(rt, tests)
    else:
        sources = [f for f in step["files"] if f not in step.get("tests", [])]
        command = smoke_command(rt, sources)
    result = rt.sandbox.run(rt.repo, command, rt.recipe.sandbox_image)
    rt.logger.event("tests", step=step["id"], passed=result.passed, exit_code=result.exit_code,
                    stats=result.stats, command=command, duration=result.duration)
    return result


def generated_test_path(rt: Runtime, source_path: str) -> str:
    stem = posixpath.splitext(source_path)[0].replace("/", "_").replace("-", "_").replace(".", "_")
    return rt.recipe.test_file_template.format(stem=stem)
