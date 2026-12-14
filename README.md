<div align="center">

# 🧬 AI Codebase Migration Agent

### Migrates legacy codebases one dependency layer at a time, tests every step in a sandbox, and fixes its own mistakes

**Tree-Sitter dependency graphs · LangGraph self-healing loop · Docker sandboxes · DeepSeek · one stacked PR per layer**

[![CI](https://github.com/RatneshwarPandey12220865/ai-codebase-migration-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/RatneshwarPandey12220865/ai-codebase-migration-agent/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.10+-3776AB?logo=python&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-agent_loop-1C3C3C)
![Tree-sitter](https://img.shields.io/badge/Tree--sitter-AST-5C9E31)
![LibCST](https://img.shields.io/badge/LibCST-codemods-8A2BE2)
![Docker](https://img.shields.io/badge/Docker-sandboxed_tests-2496ED?logo=docker&logoColor=white)
![DeepSeek](https://img.shields.io/badge/LLM-DeepSeek_chat_%2B_reasoner-4D6BFE)

[Try it in 30 seconds](#-try-it-in-30-seconds-no-api-key-no-docker) · [How it works](#-how-it-works) · [CLI](#-cli) · [Design decisions](#-design-decisions) · [Tests](#-tests)

</div>

---

> **The problem.** Asking an LLM to "convert this repo to Python 3" breaks things in ways nobody notices until production. Real migrations need ordering (utilities before the code that calls them), a safety net (tests that pass on the *old* code first), and a way to recover when step 5 exposes a mistake made in step 2.
>
> **This agent does all three.** It builds a dependency graph, migrates leaves first, writes characterization tests against the legacy code, uses deterministic codemods wherever rules are enough, calls the LLM only for what needs judgement, and runs a reasoning model over stack traces until the tests pass again.

## ✨ Highlights

| | |
|---|---|
| 🌳 **Graph-ordered plan** | Tree-Sitter parses every file (even Python 2), imports become a NetworkX graph, cycles collapse into one unit, and topological layers give a migration order the LLM **cannot** get wrong. |
| 🧪 **Tests before changes** | Characterization tests are generated for uncovered files and **run against the original code** in a Python 2.7 image first. Tests that don't pass on legacy code are repaired once, then dropped. |
| 🔧 **Rules first, LLM second** | Tree-Sitter byte-range edits and LibCST codemods do the mechanical work; DeepSeek sends small SEARCH/REPLACE edits only for what rules can't express. Every edit is syntax-checked. |
| 🩹 **Self-healing loop** | On failure, `deepseek-reasoner` reads the traceback and may patch **any file migrated so far**, because a step-2 failure is often a step-1 mistake. Earlier attempts are fed back so it doesn't repeat itself. |
| 🔒 **Locked-down sandbox** | Tests run in a throwaway container: no network, memory and PID limits, `cap_drop=ALL`, `no-new-privileges`, non-root user, on a copy of the repo. |
| 🔀 **Reviewable output** | One branch and one PR per layer, each stacked on the previous one. Failed steps become draft `[WIP]` PRs. A JSONL event log and `report.md` record every decision. |
| 👀 **Zero-setup dry run** | `codemigrate preview` shows the codemod diff and what's left for the LLM, without an API key, Docker or git. |

## ⚡ Try it in 30 seconds (no API key, no Docker)

```bash
pip install -e ".[dev]"
codemigrate preview examples/legacy_py2_app --no-diff
```

Real output on the bundled Python 2 sample:

```text
┌───────┬───────────────────────┬───────┬───────────┬────────────────────────────────────────────────────────┐
│ layer │ file                  │ +/-   │ status    │ left for the LLM pass                                  │
├───────┼───────────────────────┼───────┼───────────┼────────────────────────────────────────────────────────┤
│ 1     │ services/__init__.py  │ +0/-0 │ unchanged │ -                                                      │
│ 1     │ textutils/__init__.py │ +0/-0 │ unchanged │ -                                                      │
│ 1     │ textutils/numbers.py  │ +1/-1 │ rewritten │ line 8: `/` may need to become `//` (integer division) │
│ 1     │ textutils/strings.py  │ +4/-4 │ rewritten │ -                                                      │
│ 2     │ services/report.py    │ +3/-3 │ rewritten │ -                                                      │
│ 3     │ app.py                │ +1/-1 │ rewritten │ -                                                      │
│ 3     │ tests/test_report.py  │ +1/-1 │ rewritten │ -                                                      │
└───────┴───────────────────────┴───────┴───────────┴────────────────────────────────────────────────────────┘
5/7 files rewritten by codemods; 1 still need the LLM pass. Nothing was written.
```

That one flagged line, `sum(values) / len(values)`, is the integer-division bug planted in the sample. No codemod can fix it safely because it depends on intent; it is exactly what the LLM pass, or the healer reading the failing test, is for.

<details>
<summary><b>🗺️ The sample's dependency graph, generated by <code>codemigrate index examples/legacy_py2_app --mermaid</code></b></summary>

```mermaid
flowchart BT
    subgraph L1["Layer 1"]
        f1["services/__init__.py"]
        f4["textutils/__init__.py"]
        f5["textutils/numbers.py"]
        f6["textutils/strings.py"]
    end
    subgraph L2["Layer 2"]
        f2["services/report.py"]
    end
    subgraph L3["Layer 3"]
        f0["app.py"]
        f3["tests/test_report.py"]
    end
    f0 --> f2
    f2 --> f5
    f2 --> f6
    f3 --> f2
```

</details>

## 🏗️ How it works

```mermaid
flowchart LR
    A[Repo or git URL] --> B[Tree-Sitter parse]
    B --> C[NetworkX import graph<br/>cycles collapsed]
    C --> D[Planner<br/>topological layers]
    D --> E[Start step]
    E --> F[Generate tests<br/>verify on legacy runtime]
    F --> G[Modify<br/>codemods → LLM edits]
    G --> H{Run tests<br/>in sandbox}
    H -- pass --> I[Commit + stacked PR]
    I --> E
    H -- fail --> J[Heal<br/>deepseek-reasoner]
    J -- retry ≤ N --> H
    J -- exhausted --> K[Draft WIP PR<br/>stop or continue]
    I --> L[(report.md +<br/>events.jsonl)]
```

| Stage | Module | What it does |
|---|---|---|
| Repo indexing | [`ingestion/parser.py`](migration_agent/ingestion/parser.py), [`ingestion/graph.py`](migration_agent/ingestion/graph.py) | Extracts symbols, imports and references with Tree-Sitter (the Python grammar still parses Python 2), resolves imports into a file graph, collapses cycles. |
| Migration DAG | [`agents/planner.py`](migration_agent/agents/planner.py) | Leaves first, then core services, then entry points. Large layers are chunked; legacy tests attach to the step where their last dependency lands. DeepSeek only names and annotates steps. |
| TDD baseline | [`agents/test_generator.py`](migration_agent/agents/test_generator.py) | Characterization tests for uncovered files, verified against the **original** code in a legacy image. |
| Hybrid rewriting | [`agents/modifier.py`](migration_agent/agents/modifier.py), [`transforms/`](migration_agent/transforms) | Codemods first (Tree-Sitter byte-range edits, LibCST renames, CJS → ESM transforms), then targeted SEARCH/REPLACE edits from DeepSeek. Invalid edits are retried with the error, then discarded. |
| Context truncation | [`ingestion/context.py`](migration_agent/ingestion/context.py) | The prompt holds the target file plus the **signatures** of what it imports and of its direct callers, never whole folders. |
| Sandbox | [`sandbox/runner.py`](migration_agent/sandbox/runner.py) | Isolated, resource-limited container on a copy of the repo. |
| Self-healing | [`agents/healer.py`](migration_agent/agents/healer.py) | Diagnoses from the stack trace and patches any already-migrated file; baseline-verified tests are read-only. |
| PRs | [`vcs/git.py`](migration_agent/vcs/git.py), [`workflow.py`](migration_agent/workflow.py) | `migration/<recipe>/step-NN-…` branches, each PR targeting the previous step's branch. |
| Dry run | [`preview.py`](migration_agent/preview.py) | In-memory codemods in layer order, unified diffs, residual-pattern hints and Mermaid export. |

## 🚀 Full run

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -e ".[dev,neo4j]"
cp .env.example .env                                  # set DEEPSEEK_API_KEY=sk-...
codemigrate check                                     # pings DeepSeek and Docker
codemigrate build-sandbox                             # Python 3 target + Python 2.7 baseline images

cp -r examples/legacy_py2_app /tmp/demo               # the agent commits inside the target repo
codemigrate plan /tmp/demo                            # ordered steps, no changes
codemigrate run  /tmp/demo --no-pr                    # full loop, local branches only
```

## 🖥️ CLI

```bash
codemigrate recipes                                   # list recipes
codemigrate preview <path> [-r py2to3|cjs2esm]        # dry run: codemod diff + what's left for the LLM
codemigrate index   <path|git-url> [--mermaid|--neo4j]
codemigrate plan    <path|git-url> -r py2to3
codemigrate run     <path|git-url> -r py2to3 [options]

codemigrate run ./my-node-app -r cjs2esm              # CommonJS -> ESM
codemigrate run ./svc -r custom --language python --from "Flask 2" --to "FastAPI" \
    -i "Convert blueprints to APIRouter; keep URL paths identical"
```

<details>
<summary><b>All <code>run</code> options</b></summary>

| Option | Effect |
|---|---|
| `--no-llm` | Deterministic codemods only. No DeepSeek calls. |
| `--no-generate-tests` / `--no-baseline` | Skip TDD test generation, or skip verifying generated tests on legacy code. |
| `--no-pr` / `--no-git` | Local branches only, or edit files in place. |
| `--local-sandbox` | Run tests on the host without Docker. **Not isolated**: trusted code only. |
| `--continue-on-failure` | Keep going after a step exhausts its healing attempts. |
| `-i "..."` | Extra migration rules passed to every agent. |
| `--workers N` | Parallel DeepSeek calls per step (files within a layer are independent). |

`preview` options: `-f/--file` (repeatable) to limit files, `--no-diff` for the summary only, `--patch out.patch` to save the diff.

Every `run` writes `.migration_workspace/runs/<run-id>/events.jsonl` and `report.md`. Set `LANGCHAIN_TRACING_V2=true` and a LangSmith key to trace every LLM call.

</details>

<details>
<summary><b>Configuration (<code>.env</code>)</b></summary>

| Variable | Default | Notes |
|---|---|---|
| `DEEPSEEK_API_KEY` | none | Required unless `--no-llm`. |
| `DEEPSEEK_BASE_URL` | `https://api.deepseek.com` | OpenAI-compatible endpoint. |
| `DEEPSEEK_MODEL` | `deepseek-chat` | Code edits and test generation. |
| `DEEPSEEK_REASONER_MODEL` | `deepseek-reasoner` | Planning and healing when `USE_REASONER_FOR_HEALING=true`. |
| `GITHUB_TOKEN` | none | Repo scope, to push branches and open PRs. |
| `NEO4J_URI` / `NEO4J_USER` / `NEO4J_PASSWORD` | none | Optional graph mirror (`docker compose up neo4j`). |
| `SANDBOX_NETWORK` | `false` | `true` lets the sandbox install requirements. |
| `MAX_HEAL_ATTEMPTS` | `3` | Healing attempts per step. |
| `MAX_FILES_PER_STEP` | `8` | Max files per step, which is also PR size. |

</details>

## 🧠 Design decisions

<details open>
<summary><b>Why does the LLM never decide the migration order?</b></summary>

Ordering is a graph problem with a correct answer. Topological layers over the import graph guarantee every file is migrated after what it depends on, so the LLM only names and annotates steps. Keeping the model away from decisions that have a deterministic answer removes a whole class of failures.
</details>

<details>
<summary><b>Why codemods before the LLM?</b></summary>

`print x` → `print(x)` has one right answer, and a codemod gets it right every time for free. Spending model calls on it adds cost and a chance of drift. The LLM gets a file that is already mostly migrated and is asked only for the judgement calls, such as integer division, dict views and bytes vs str.
</details>

<details>
<summary><b>Why can the healer edit files from earlier steps?</b></summary>

In a layered migration, a failing test in step 4 is often caused by a subtle change in a utility migrated in step 1. A healer limited to the current step would patch around the symptom. Baseline-verified tests are read-only, so it can't make tests pass by weakening them.
</details>

<details>
<summary><b>Why stacked PRs?</b></summary>

A 200-file migration PR doesn't get reviewed; it gets rubber-stamped. One PR per dependency layer gives reviewers small, ordered diffs, and a failed step becomes a draft PR with the context attached instead of a lost run.
</details>

## ✅ Tests

```bash
pytest -q        # 25 tests
```

- parser and graph: Python 2 input, cycles, relative imports, JS resolution
- codemods and SEARCH/REPLACE application
- full LangGraph runs with a scripted LLM: deterministic-only, self-healing, modifier path, and CJS → ESM executed with real `node --test`
- dry-run preview: no writes, layer order, residual hints, patch output, Mermaid export, CLI

GitHub Actions runs the suite on Python 3.11 and 3.12 plus a `preview` smoke test on every push.

## 🧩 Adding a recipe

A recipe ([`transforms/recipes.py`](migration_agent/transforms/recipes.py)) bundles codemods `(path, source, index) -> source`, LLM guidelines, a syntax validator, the sandbox image and test command, and an optional legacy baseline image. Write deterministic rules for anything mechanical and let the guidelines cover what needs judgement.

## 📏 Scope and limitations

- **Languages:** Python and JavaScript. TypeScript and Vue SFCs need their Tree-Sitter grammars added to `ingestion/parser.py`.
- **Incremental CJS → ESM** relies on Node ≥ 22's `require(esm)`; the healer handles leftover default/named export mismatches.
- **Safety is bounded by tests.** Steps with no tests fall back to an import smoke check, which is why the TDD baseline step matters.
- **Residual hints in `preview` are heuristics.** They point at likely LLM work; they are not a guarantee of correctness.

---

<div align="center">

Built by **[Ratneshwar Pandey](https://github.com/RatneshwarPandey12220865)** · [Portfolio](https://ratneshwarpandey12220865.github.io/) · [LinkedIn](https://www.linkedin.com/in/ratneshwar-pandey-a91bb5244)

</div>
