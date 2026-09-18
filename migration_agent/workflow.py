"""LangGraph state machine for the migration loop.

    plan ─> start_step ─> generate_tests ─> modify ─> run_tests ──pass──> publish ─> next_step ─┐
                ▲                                        │  ▲                                    │
                │                                   fail │  │ retry                              │
                │                                        ▼  │                                    │
                │                                       heal ──(attempts exhausted)─> fail_step ─┤
                └───────────────────────────────── more steps ◄──────────────────────────────────┘
                                                                  no more steps ─> finalize ─> END
"""

from __future__ import annotations

import logging

from langgraph.graph import END, START, StateGraph

from .agents import healer, modifier, planner, test_generator, tester
from .runtime import MigrationState, Runtime, StepState
from .sandbox.runner import TestResult
from .vcs.git import slugify

log = logging.getLogger(__name__)


def _update_step(state: MigrationState, **changes) -> list[StepState]:
    steps = [dict(s) for s in state["steps"]]
    steps[state["current"]].update(changes)
    return steps


def _pr_body(rt: Runtime, step: StepState, result: dict | None, diagnoses: list[str]) -> str:
    stats = (result or {}).get("stats", {})
    lines = [
        f"## Migration step {step['id']}: {step['name']}",
        f"**Migration:** {rt.recipe.description}",
        "",
        step.get("notes") or "",
        "",
        "### Files migrated",
        *[f"- `{f}`" for f in step["files"]],
    ]
    if step.get("generated_tests"):
        lines += ["", "### Generated baseline tests (TDD)"]
        lines += [f"- `{t}`{' (baseline unverified)' if t in step.get('unverified_tests', []) else ' (passes on legacy code)'}"
                  for t in step["generated_tests"]]
    lines += ["", "### Verification",
              f"- Sandbox command: `{(result or {}).get('command', 'n/a')}`",
              f"- Result: {'✅ passing' if (result or {}).get('passed') else '❌ failing'} {stats or ''}",
              f"- Self-healing attempts: {step.get('heal_attempts', 0)}"]
    earlier = [f for f in step.get("healed_files", []) if f not in step["files"]]
    if earlier:
        lines += ["", "### Fixes to files from earlier steps", *[f"- `{f}`" for f in earlier]]
    if diagnoses:
        lines += ["", "### Healing log", *[f"{i + 1}. {d}" for i, d in enumerate(diagnoses)]]
    lines += ["", "_Opened automatically by the AI Codebase Migration Agent (DeepSeek + LangGraph)._"]
    return "\n".join(lines)


def build_workflow(rt: Runtime):
    graph = StateGraph(MigrationState)

    def plan_node(state: MigrationState):
        steps, global_notes = planner.plan(rt)
        base = rt.git.current_branch() if rt.git else ""
        log.info("Planned %d migration steps", len(steps))
        return {"steps": steps, "current": 0, "base_branch": base, "global_notes": global_notes,
                "status": "running" if steps else "completed",
                "events": [{"kind": "plan", "steps": len(steps)}]}

    def start_step(state: MigrationState):
        step = state["steps"][state["current"]]
        prev = [s for s in state["steps"][: state["current"]] if s.get("branch")]
        base = prev[-1]["branch"] if prev else state.get("base_branch", "")
        branch = f"migration/{rt.recipe.name}/step-{step['id']:02d}-{slugify(step['name'])}"
        if rt.git:
            rt.git.checkout_new(branch, base or "HEAD")
        log.info("Step %d/%d: %s (%d files)", step["id"], len(state["steps"]), step["name"], len(step["files"]))
        rt.logger.event("step_start", step=step["id"], name=step["name"], files=step["files"], branch=branch)
        return {"steps": _update_step(state, status="running", branch=branch if rt.git else "", base_branch=base),
                "heal_attempts": 0, "heal_log": []}

    def generate_tests_node(state: MigrationState):
        step = state["steps"][state["current"]]
        generated, unverified = test_generator.generate_tests_for_step(rt, step)
        return {"steps": _update_step(state, generated_tests=generated, unverified_tests=unverified)}

    def modify_node(state: MigrationState):
        step = state["steps"][state["current"]]
        changes = modifier.migrate_step(rt, step, state.get("global_notes", ""))
        invalid = [c.path for c in changes if not c.valid]
        return {"events": [{"kind": "modify", "step": step["id"], "invalid": invalid,
                            "changed": sum(c.codemod_changed or c.llm_edits > 0 for c in changes)}]}

    def run_tests_node(state: MigrationState):
        result = tester.run_step_tests(rt, state)
        log.info("  tests %s %s", "passed" if result.passed else "FAILED", result.stats or f"(exit {result.exit_code})")
        return {"test_result": result.to_dict()}

    def heal_node(state: MigrationState):
        attempts = state.get("heal_attempts", 0) + 1
        outcome = healer.heal(rt, state, TestResult.from_dict(state["test_result"]))
        step = state["steps"][state["current"]]
        healed = list(dict.fromkeys(step.get("healed_files", []) + outcome["changed"]))
        return {"heal_attempts": attempts, "heal_log": state.get("heal_log", []) + [outcome["diagnosis"]],
                "steps": _update_step(state, heal_attempts=attempts, healed_files=healed)}

    def publish(state: MigrationState, failed: bool = False):
        step = state["steps"][state["current"]]
        files = list(dict.fromkeys(step["files"] + step.get("generated_tests", []) + step.get("healed_files", [])))
        status = "failed" if failed else "passed"
        commit = pr_url = None
        if rt.git:
            prefix = "[WIP] " if failed else ""
            commit = rt.git.commit(files, f"{prefix}migrate({rt.recipe.name}): step {step['id']} - {step['name']}\n\n"
                                          f"{rt.recipe.description}\nFiles:\n" + "\n".join(f"- {f}" for f in files))
            if rt.prs and rt.options.open_prs and commit:
                try:
                    rt.git.push(step["branch"])
                    pr_url = rt.prs.open_or_update(
                        head=step["branch"], base=step["base_branch"],
                        title=f"{'[WIP] ' if failed else ''}Migration {step['id']}/{len(state['steps'])}: {step['name']}",
                        body=_pr_body(rt, step, state.get("test_result"), state.get("heal_log", [])),
                        draft=failed,
                    )
                    log.info("  opened PR %s", pr_url)
                except Exception as exc:
                    log.error("  could not push/open PR: %s", exc)
        rt.logger.event("step_done", step=step["id"], status=status, commit=commit, pr=pr_url)
        return {"steps": _update_step(state, status=status, commit=commit or "", pr_url=pr_url or "")}

    def commit_step(state: MigrationState):
        return publish(state)

    def fail_step(state: MigrationState):
        log.error("  step %d failed after %d healing attempts", state["steps"][state["current"]]["id"],
                  state.get("heal_attempts", 0))
        update = publish(state, failed=True)
        if not rt.options.continue_on_failure:
            update["status"] = "failed"
        return update

    def next_step(state: MigrationState):
        return {"current": state["current"] + 1}

    def finalize(state: MigrationState):
        status = state.get("status", "running")
        if status == "running":
            status = "failed" if any(s["status"] == "failed" for s in state["steps"]) else "completed"
        rt.logger.event("finished", status=status)
        return {"status": status}

    # --------------------------------------------------------------- routing
    def after_plan(state: MigrationState):
        return "start_step" if state["steps"] else "finalize"

    def after_tests(state: MigrationState):
        if state["test_result"]["passed"]:
            return "commit_step"
        if rt.healer_llm is not None and state.get("heal_attempts", 0) < rt.options.max_heal_attempts:
            return "heal"
        return "fail_step"

    def after_fail(state: MigrationState):
        return "finalize" if state.get("status") == "failed" else "next_step"

    def after_next(state: MigrationState):
        return "start_step" if state["current"] < len(state["steps"]) else "finalize"

    graph.add_node("plan", plan_node)
    graph.add_node("start_step", start_step)
    graph.add_node("generate_tests", generate_tests_node)
    graph.add_node("modify", modify_node)
    graph.add_node("run_tests", run_tests_node)
    graph.add_node("heal", heal_node)
    graph.add_node("commit_step", commit_step)
    graph.add_node("fail_step", fail_step)
    graph.add_node("next_step", next_step)
    graph.add_node("finalize", finalize)

    graph.add_edge(START, "plan")
    graph.add_conditional_edges("plan", after_plan, ["start_step", "finalize"])
    graph.add_edge("start_step", "generate_tests")
    graph.add_edge("generate_tests", "modify")
    graph.add_edge("modify", "run_tests")
    graph.add_conditional_edges("run_tests", after_tests, ["commit_step", "heal", "fail_step"])
    graph.add_edge("heal", "run_tests")
    graph.add_edge("commit_step", "next_step")
    graph.add_conditional_edges("fail_step", after_fail, ["next_step", "finalize"])
    graph.add_conditional_edges("next_step", after_next, ["start_step", "finalize"])
    graph.add_edge("finalize", END)
    return graph.compile()


def render_report(rt: Runtime, state: MigrationState) -> str:
    lines = [f"# Migration report: {rt.recipe.description}", "",
             f"- Repository: `{rt.repo}`", f"- Status: **{state.get('status')}**", f"- Run id: `{rt.logger.run_id}`", "",
             "| # | Step | Files | Generated tests | Heal attempts | Status | PR / branch |",
             "|---|------|-------|-----------------|---------------|--------|-------------|"]
    for s in state.get("steps", []):
        where = s.get("pr_url") or (f"`{s['branch']}`" if s.get("branch") else "-")
        lines.append(f"| {s['id']} | {s['name']} | {len(s['files'])} | {len(s.get('generated_tests', []))} | "
                     f"{s.get('heal_attempts', 0)} | {s['status']} | {where} |")
    return "\n".join(lines) + "\n"
