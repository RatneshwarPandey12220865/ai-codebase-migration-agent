"""Shared runtime objects (non-serializable) and the serializable graph state."""

from __future__ import annotations

import json
import operator
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, TypedDict

from .config import Settings
from .ingestion.graph import RepoIndex
from .llm import ChatModel
from .sandbox.runner import Sandbox
from .transforms.recipes import Recipe
from .vcs.git import GitRepo, PullRequestClient


class StepState(TypedDict, total=False):
    id: int
    name: str
    notes: str
    files: list[str]  # source + legacy test files migrated in this step
    tests: list[str]  # legacy test files among ``files``
    generated_tests: list[str]
    unverified_tests: list[str]  # generated tests without a passing baseline run
    healed_files: list[str]  # files changed by the healer (may belong to earlier steps)
    status: str  # pending | running | passed | failed | skipped
    branch: str
    base_branch: str
    pr_url: str
    heal_attempts: int
    commit: str


class MigrationState(TypedDict, total=False):
    steps: list[StepState]
    current: int
    base_branch: str
    global_notes: str
    test_result: dict
    heal_attempts: int
    heal_log: list[str]
    events: Annotated[list[dict], operator.add]
    status: str  # running | completed | failed


@dataclass
class RunOptions:
    generate_tests: bool = True
    baseline: bool = True
    open_prs: bool = True
    continue_on_failure: bool = False
    extra_instructions: str = ""
    max_heal_attempts: int = 3
    max_workers: int = 4
    only_files: list[str] | None = None


class RunLogger:
    """Append-only JSONL event log per run (LangSmith traces the LLM calls)."""

    def __init__(self, workspace: Path, run_id: str | None = None):
        self.run_id = run_id or time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        self.dir = workspace / "runs" / self.run_id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "events.jsonl"
        self._lock = threading.Lock()

    def event(self, kind: str, **data) -> dict:
        record = {"ts": time.time(), "kind": kind, **data}
        with self._lock, self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, default=str) + "\n")
        return record

    def write(self, name: str, content: str) -> Path:
        path = self.dir / name
        path.write_text(content, encoding="utf-8")
        return path


@dataclass
class Runtime:
    settings: Settings
    recipe: Recipe
    repo: Path
    index: RepoIndex
    sandbox: Sandbox
    logger: RunLogger
    options: RunOptions = field(default_factory=RunOptions)
    llm: ChatModel | None = None  # None = deterministic codemods only
    reasoning_llm: ChatModel | None = None
    git: GitRepo | None = None
    prs: PullRequestClient | None = None
    baseline_sandbox: Sandbox | None = None  # must provide the *legacy* runtime

    @property
    def healer_llm(self) -> ChatModel | None:
        return self.reasoning_llm or self.llm
