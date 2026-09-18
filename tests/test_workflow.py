"""End-to-end LangGraph runs with a scripted LLM and the local (host) sandbox."""

import json
import subprocess

import pytest

from migration_agent.config import Settings
from migration_agent.ingestion.graph import RepoIndex
from migration_agent.runtime import RunLogger, RunOptions, Runtime
from migration_agent.sandbox.runner import LocalSandbox
from migration_agent.transforms.recipes import get_recipe
from migration_agent.vcs.git import GitRepo
from migration_agent.workflow import build_workflow

from .conftest import FakeLLM

HEAL_FIX = """DIAGNOSIS: Python 3 true division changed average()/percent() from floor to float division.

textutils/numbers.py
<<<<<<< SEARCH
    return sum(values) / len(values)
=======
    return sum(values) // len(values)
>>>>>>> REPLACE

textutils/numbers.py
<<<<<<< SEARCH
    return part * 100 / whole
=======
    return part * 100 // whole
>>>>>>> REPLACE
"""

PLAN_JSON = json.dumps({"steps": [{"id": 1, "name": "Text utilities", "notes": "watch int division"},
                                  {"id": 2, "name": "Report service", "notes": ""},
                                  {"id": 3, "name": "CLI entry point", "notes": ""}],
                        "global_notes": "Leaf modules first."})


def make_runtime(repo, tmp_path, recipe="py2to3", llm=None, **opts) -> Runtime:
    settings = Settings(_env_file=None, workspace_dir=tmp_path / "ws", max_heal_attempts=2)
    r = get_recipe(recipe)
    return Runtime(
        settings=settings, recipe=r, repo=repo, index=RepoIndex.build(repo, r.language),
        sandbox=LocalSandbox(timeout=120), logger=RunLogger(settings.workspace_dir),
        options=RunOptions(max_heal_attempts=2, generate_tests=False, **opts),
        llm=llm, reasoning_llm=None, git=GitRepo(repo),
    )


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True).stdout


def test_deterministic_only_run_stops_at_semantic_bug(py2_repo, tmp_path):
    rt = make_runtime(py2_repo, tmp_path)
    final = build_workflow(rt).invoke({"events": []}, config={"recursion_limit": 500})
    statuses = [s["status"] for s in final["steps"]]
    # step 1 (leaf utils) migrates cleanly; step 2's tests expose integer division, no LLM to heal it
    assert statuses == ["passed", "failed", "pending"]
    assert final["status"] == "failed"
    assert "print(" in (py2_repo / "services/report.py").read_text()


def test_self_healing_loop_fixes_integer_division(py2_repo, tmp_path):
    llm = FakeLLM({
        "planning an incremental codebase migration": PLAN_JSON,
        "mechanical codebase migration": "NO_CHANGES",   # modifier misses the division issue
        "fixing test failures": HEAL_FIX,                 # healer finds it from the stack trace
    })
    rt = make_runtime(py2_repo, tmp_path, llm=llm)
    final = build_workflow(rt).invoke({"events": []}, config={"recursion_limit": 500})

    assert final["status"] == "completed", final["test_result"]["output"][-2000:]
    assert [s["name"] for s in final["steps"]] == ["Text utilities", "Report service", "CLI entry point"]
    report_step = final["steps"][1]
    assert report_step["heal_attempts"] == 1
    assert "textutils/numbers.py" in report_step["healed_files"]  # fixed a file from an earlier step
    assert "sum(values) // len(values)" in (py2_repo / "textutils/numbers.py").read_text()

    # one stacked branch + commit per step
    branches = git(py2_repo, "branch", "--list", "migration/*").split()
    assert len([b for b in branches if b.startswith("migration/")]) == 3
    assert "numbers.py" in git(py2_repo, "show", "--stat", final["steps"][1]["branch"])


def test_modifier_applies_llm_search_replace(py2_repo, tmp_path):
    fix = HEAL_FIX.split("\n", 2)[2]  # drop the DIAGNOSIS line, keep the blocks
    llm = FakeLLM({"planning": PLAN_JSON, "mechanical codebase migration": fix})
    rt = make_runtime(py2_repo, tmp_path, llm=llm)
    final = build_workflow(rt).invoke({"events": []}, config={"recursion_limit": 500})
    assert final["status"] == "completed"
    assert all(s["heal_attempts"] == 0 for s in final["steps"])


@pytest.mark.skipif(subprocess.run(["node", "--version"], capture_output=True).returncode != 0,
                    reason="node not installed")
def test_cjs2esm_end_to_end(cjs_repo, tmp_path):
    rt = make_runtime(cjs_repo, tmp_path, recipe="cjs2esm")
    final = build_workflow(rt).invoke({"events": []}, config={"recursion_limit": 500})
    assert final["status"] == "completed", final["test_result"]["output"][-2000:]
    stats = (cjs_repo / "lib/stats.js").read_text()
    assert "import { sum, round } from './math.js';" in stats
    assert "export const mean" in stats
    index = (cjs_repo / "index.js").read_text()
    assert "import * as stats from './lib/stats.js';" in index
    assert "export default describe;" in index
    assert "require(" not in (cjs_repo / "test/stats.test.js").read_text()
