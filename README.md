# AI Codebase Migration Agent

An agent that migrates codebases step by step: **Tree-Sitter** dependency graphs, a **LangGraph** self-healing loop, **Docker** test sandboxes, and the **DeepSeek** LLM. It opens one stacked PR per migration layer.

Built-in recipes are **Python 2 → 3** and **CommonJS → ESM**. There is also a `custom` LLM-only recipe for other migrations, such as Flask → FastAPI.

```
 Ingestion         Tree-Sitter AST ──> NetworkX graph (+ optional Neo4j mirror)
                                   │
 LangGraph loop    plan ─> start_step ─> generate_tests ─> modify ─> run_tests ─pass─> commit/PR ─> next
                                                                        │  ▲
                                                                   fail ▼  │ retry (max N)
                                                                        heal ─(exhausted)─> fail_step
 Output            stacked git branches + GitHub PRs, JSONL event log, report.md, LangSmith traces
```

## How it works

| Stage | Module | What it does |
|---|---|---|
| Repo indexing | `ingestion/parser.py`, `ingestion/graph.py` | Uses Tree-Sitter to extract symbols, imports and references. The Python grammar still parses Python 2. Imports resolve into a file graph, and import cycles collapse into one unit. |
| Migration DAG | `agents/planner.py` | Topological layers put leaf utilities first, then core services, then entry points. Big layers are split into chunks, and legacy tests are attached to the step where their last dependency lands. DeepSeek only names and annotates the steps, so it can never produce an invalid order. |
| TDD baseline | `agents/test_generator.py` | Writes characterization tests for source files that no test covers, then runs them against the **original** code in a legacy runtime (Python 2.7 image). Tests that fail on legacy code are repaired once, then dropped. |
| Hybrid rewriting | `agents/modifier.py`, `transforms/*` | Deterministic codemods run first: Tree-Sitter byte-range edits for Python 2 syntax, then LibCST for semantic renames, or Tree-Sitter for CJS → ESM. DeepSeek then sends targeted SEARCH/REPLACE edits for anything the rules can't express, such as `/` → `//`, `dict.keys()` views or `urllib2`. Every edit is syntax-validated, and invalid LLM edits are retried with the error, then discarded. |
| Context truncation | `ingestion/context.py` | The prompt contains the target file, the **signatures** of the symbols it imports, and the signatures of its direct callers. Whole folders are never sent. |
| Sandbox | `sandbox/runner.py` | Runs tests in a throwaway container: no network, memory and PID limits, `cap_drop=ALL`, `no-new-privileges`, non-root user. The repo is copied first, so tests never touch the real tree. |
| Self-healing | `agents/healer.py` | `deepseek-reasoner` reads the stack trace, diagnoses the root cause and patches any file migrated so far. That matters because a step-2 failure is often a step-1 mistake. Baseline-verified tests are read-only, and earlier failed attempts are fed back to it. |
| PRs | `vcs/git.py`, `workflow.py` | Each step gets its own branch (`migration/<recipe>/step-NN-…`), stacked on the previous step's branch. With a `GITHUB_TOKEN` and a GitHub remote, the agent pushes each branch and opens a PR against the previous one. Failed steps become draft `[WIP]` PRs. |

## Quick start

```bash
python -m venv .venv
.venv\Scripts\activate              # Windows  (source .venv/bin/activate on Linux/macOS)
pip install -e ".[dev,neo4j]"

cp .env.example .env                # then set DEEPSEEK_API_KEY=sk-...
codemigrate check                   # pings DeepSeek and Docker
codemigrate build-sandbox           # builds the Python 3 target + Python 2.7 baseline images
```

Try it on the bundled Python 2 sample. Work on a copy, because the agent commits to branches inside the target repo:

```bash
cp -r examples/legacy_py2_app /tmp/demo
codemigrate plan /tmp/demo                     # preview the ordered steps (no changes)
codemigrate run  /tmp/demo --no-pr             # full loop, local branches only
```

The sample includes an integer-division bug (`sum(values) / len(values)`) that no codemod can fix safely. DeepSeek fixes it during modification, or the healer fixes it from the failing test's traceback.

## CLI

```bash
codemigrate recipes                                   # list recipes
codemigrate index  <path|git-url> [--neo4j]           # dependency layers (+ sync to Neo4j)
codemigrate plan   <path|git-url> -r py2to3           # show migration steps
codemigrate run    <path|git-url> -r py2to3 [options] # migrate

# CommonJS -> ESM
codemigrate run ./my-node-app -r cjs2esm

# Any other migration (LLM only, still dependency-ordered, sandboxed and self-healing)
codemigrate run ./svc -r custom --language python --from "Flask 2" --to "FastAPI" \
    -i "Convert blueprints to APIRouter; keep URL paths identical"
```

| Option | Effect |
|---|---|
| `--no-llm` | Deterministic codemods only. No DeepSeek calls. |
| `--no-generate-tests` / `--no-baseline` | Skip TDD test generation, or skip checking generated tests against legacy code. |
| `--no-pr` / `--no-git` | Local branches only, or edit files in place. |
| `--local-sandbox` | Run tests on the host without Docker. **Not isolated**, so use it only for trusted code. |
| `--continue-on-failure` | Keep going after a step exhausts its healing attempts. |
| `-i "..."` | Extra migration rules passed to every agent. |
| `--workers N` | Number of parallel DeepSeek calls per step. Files in one layer are independent. |

Every run writes `.migration_workspace/runs/<run-id>/events.jsonl` and `report.md`. Set `LANGCHAIN_TRACING_V2=true` plus a LangSmith key in `.env` to trace every LLM call.

## Configuration (`.env`)

| Variable | Default | Notes |
|---|---|---|
| `DEEPSEEK_API_KEY` | none | Required unless you pass `--no-llm`. |
| `DEEPSEEK_BASE_URL` | `https://api.deepseek.com` | The OpenAI-compatible endpoint. |
| `DEEPSEEK_MODEL` | `deepseek-chat` | Used for code edits and test generation. |
| `DEEPSEEK_REASONER_MODEL` | `deepseek-reasoner` | Used for planning and healing when `USE_REASONER_FOR_HEALING=true`. |
| `GITHUB_TOKEN` | none | Needs repo scope to push branches and open PRs. |
| `NEO4J_URI` / `NEO4J_USER` / `NEO4J_PASSWORD` | none | Optional graph mirror. `docker compose up neo4j` starts one. |
| `SANDBOX_NETWORK` | `false` | Set `true` to `pip install -r requirements.txt` / `npm install` inside the sandbox. |
| `MAX_HEAL_ATTEMPTS` | `3` | Healing attempts per step before it's marked failed. |
| `MAX_FILES_PER_STEP` | `8` | Upper bound on files per step, which is also PR size. |

## Adding a recipe

A recipe (`transforms/recipes.py`) bundles:
- codemods: `(path, source, index) -> source`
- LLM guidelines
- a syntax validator
- the sandbox image and test command
- an optional legacy baseline image

Write deterministic rules for anything mechanical, and let the guidelines cover what needs judgement.

## Tests

```bash
pytest -q
```

The suite covers:
- the parser and graph, including Python 2 input, cycles and relative imports
- the codemods
- SEARCH/REPLACE application
- full LangGraph runs with a scripted LLM: a deterministic-only run, the self-healing path, the modifier path, and CJS → ESM with real `node --test`

## Scope and limitations

- **Languages:** Python and JavaScript. Vue SFCs and TypeScript need their Tree-Sitter grammars added to `ingestion/parser.py`.
- **Tracing and logs:** LangSmith plus a local JSONL event log. The Postgres/Qdrant store from the original design isn't implemented, and DeepSeek has no embeddings API, so semantic search would need a separate embedding model.
- **Incremental CJS → ESM:** interop between migrated and unmigrated modules depends on Node ≥ 22's `require(esm)` support. The healer handles leftover default/named-export mismatches.
- **Test coverage:** the agent is only as safe as the tests it can run. Steps with no tests fall back to an import smoke check, which is why the TDD baseline step matters.
