"""Test Generator Agent (TDD step).

Before a step's files are migrated, write characterization tests for source
files that no existing test covers, then run them against the ORIGINAL code in
the legacy runtime. Tests that don't pass on legacy code are repaired once and
otherwise dropped: a baseline test must describe current behavior, not a guess.
"""

from __future__ import annotations

import logging

from ..fs import write_source
from ..ingestion.context import build_file_context
from ..llm import ask, extract_code_block
from ..runtime import Runtime, StepState
from .tester import build_test_command, generated_test_path

log = logging.getLogger(__name__)

TESTGEN_SYSTEM = """You write characterization (baseline) tests for legacy code that is about to be migrated: {migration}.
The tests pin down CURRENT observable behavior so regressions introduced by the migration are caught.

Requirements:
{requirements}
- Test only the public functions/classes of the target file, using its real import path from the repo root ({import_hint}).
- Deterministic tests only: no network, no sleeping, no reliance on the current time or random values, no writing outside a temp dir.
- Prefer small, precise assertions over broad ones. 4-12 tests total.
- Output ONE fenced code block containing the complete test file and nothing else."""

PY_REQUIREMENTS = """- Use pytest. The SAME test file must run unchanged on Python 2.7 (pytest 4.6) AND Python 3:
  no f-strings, no type hints, no keyword-only args, no `nonlocal`; use `from __future__ import print_function` if printing.
- Do not assert on the exact type of str vs unicode vs bytes values, or on dict ordering."""

JS_REQUIREMENTS = """- Use node:test and node:assert/strict, written as an ES module (.mjs).
- Load the module under test so it works whether it is CommonJS or ESM:
  `const mod = await import('<relative path>'); const api = mod.default ?? mod;` and use exports via `api.name ?? mod.name`."""


def _covered_by_existing_tests(rt: Runtime, path: str) -> bool:
    return any(rt.index.files[d].is_test for d in rt.index.dependents(path))


def _import_hint(rt: Runtime, path: str, test_path: str) -> str:
    if rt.recipe.language == "python":
        mod = path[:-3].replace("/", ".").removesuffix(".__init__")
        return f"`import {mod}` or `from {mod} import ...`"
    import posixpath

    rel = posixpath.relpath(path, posixpath.dirname(test_path))
    return f"'{rel if rel.startswith('.') else './' + rel}'"


def generate_tests_for_step(rt: Runtime, step: StepState) -> tuple[list[str], list[str]]:
    """Returns (generated test paths, unverified test paths)."""
    if rt.llm is None or not rt.options.generate_tests:
        return [], []
    generated, unverified = [], []
    for path in step["files"]:
        info = rt.index.files[path]
        if info.is_test or not info.public_symbols or _covered_by_existing_tests(rt, path):
            continue
        test_path = generated_test_path(rt, path)
        if (rt.repo / test_path).exists():
            generated.append(test_path)
            continue
        system = TESTGEN_SYSTEM.format(
            migration=rt.recipe.description,
            requirements=PY_REQUIREMENTS if rt.recipe.language == "python" else JS_REQUIREMENTS,
            import_hint=_import_hint(rt, path, test_path),
        )
        prompt = (f"{build_file_context(rt.index, path, rt.settings.max_context_chars)}\n\n"
                  f"Write the test file `{test_path}`.")
        try:
            code = extract_code_block(ask(rt.llm, system, prompt))
        except Exception as exc:
            log.warning("Test generation failed for %s: %s", path, exc)
            continue
        write_source(rt.repo / test_path, code.rstrip() + "\n")

        verified = _verify_baseline(rt, test_path, path, system, prompt, code)
        if verified is None:
            unverified.append(test_path)
            generated.append(test_path)
        elif verified:
            generated.append(test_path)
        else:
            (rt.repo / test_path).unlink(missing_ok=True)
        rt.logger.event("testgen", step=step["id"], source=path, test=test_path,
                        baseline={None: "unavailable", True: "passed", False: "dropped"}[verified])
    return generated, unverified


def _verify_baseline(rt: Runtime, test_path: str, source_path: str, system: str, prompt: str, code: str) -> bool | None:
    """True = passes on legacy code, False = dropped, None = no legacy runtime to check against."""
    if not rt.options.baseline or rt.baseline_sandbox is None or not rt.recipe.baseline_image:
        return None
    command = build_test_command(rt, [test_path], rt.recipe.baseline_test_command)
    for attempt in range(2):
        result = rt.baseline_sandbox.run(rt.repo, command, rt.recipe.baseline_image)
        if result.passed and not result.no_tests:
            return True
        if attempt == 1:
            break
        log.info("Baseline test %s fails on legacy code; asking for a correction", test_path)
        fix_prompt = (f"{prompt}\n\nYour test file:\n```\n{code}\n```\n\nIt FAILS against the current legacy code, "
                      f"so it does not describe real behavior. Test output:\n```\n{result.output[-6000:]}\n```\n"
                      "Fix the tests to match the actual behavior (delete assertions you cannot make pass). "
                      "Return the complete corrected file.")
        code = extract_code_block(ask(rt.llm, system, fix_prompt))
        write_source(rt.repo / test_path, code.rstrip() + "\n")
    log.warning("Dropping generated test %s for %s: no passing baseline", test_path, source_path)
    return False

