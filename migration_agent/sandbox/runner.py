"""Sandboxed test execution.

``DockerSandbox`` runs agent-modified code inside a throwaway container with no
network, capped memory/PIDs, all capabilities dropped and a non-root user. The
repo is copied into a temp dir first so tests can never touch the real tree.
``LocalSandbox`` is an explicit opt-in for development machines without Docker.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

log = logging.getLogger(__name__)

IMAGES_DIR = Path(__file__).parent / "images"
LOCAL_IMAGES = {
    "codemigrate-sandbox-py:latest": "Dockerfile.py",
    "codemigrate-sandbox-py2:latest": "Dockerfile.py2",
}
COPY_IGNORE = shutil.ignore_patterns(".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".migration_workspace")
MAX_OUTPUT = 60_000


@dataclass
class TestResult:
    passed: bool
    exit_code: int
    output: str
    command: str
    duration: float = 0.0
    timed_out: bool = False
    no_tests: bool = False
    stats: dict = field(default_factory=dict)

    def failing_files(self, candidates: list[str]) -> list[str]:
        """Repo files that appear in tracebacks / failure summaries."""
        text = self.output.replace("\\", "/").replace("/workspace/", "")
        hits = []
        for rel in candidates:
            if re.search(rf"(^|[\s\"'(/]){re.escape(rel)}([:\"'\s,)]|$)", text, re.MULTILINE):
                hits.append(rel)
        return hits

    def to_dict(self) -> dict:
        return {
            "passed": self.passed, "exit_code": self.exit_code, "command": self.command,
            "duration": round(self.duration, 2), "timed_out": self.timed_out, "no_tests": self.no_tests,
            "stats": self.stats, "output": self.output,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "TestResult":
        return cls(**d)


def _parse_stats(output: str) -> dict:
    stats = {}
    for key in ("passed", "failed", "errors", "error", "skipped"):
        if m := re.findall(rf"(\d+) {key}\b", output):
            stats[key.rstrip("s")] = int(m[-1])
    # node --test TAP summary: "# pass 3" / "# fail 1"
    for key in ("pass", "fail"):
        if m := re.findall(rf"^# {key} (\d+)", output, re.MULTILINE):
            stats["passed" if key == "pass" else "failed"] = int(m[-1])
    return stats


def _finish(exit_code: int, output: str, command: str, started: float, timed_out: bool = False) -> TestResult:
    if len(output) > MAX_OUTPUT:
        output = output[:5_000] + "\n...[truncated]...\n" + output[-(MAX_OUTPUT - 5_000):]
    no_tests = exit_code == 5 and "no tests ran" in output  # pytest: nothing collected
    return TestResult(
        passed=(exit_code == 0 or no_tests) and not timed_out,
        exit_code=exit_code,
        output=output,
        command=command,
        duration=time.monotonic() - started,
        timed_out=timed_out,
        no_tests=no_tests,
        stats=_parse_stats(output),
    )


class Sandbox(Protocol):
    def run(self, repo: Path, command: str, image: str) -> TestResult: ...


class DockerSandbox:
    def __init__(self, timeout: int = 600, mem_limit: str = "1g", network: bool = False):
        import docker

        self.client = docker.from_env()
        self.timeout = timeout
        self.mem_limit = mem_limit
        self.network = network

    def ensure_image(self, image: str) -> None:
        import docker

        try:
            self.client.images.get(image)
            return
        except docker.errors.ImageNotFound:
            pass
        if image in LOCAL_IMAGES:
            log.info("Building sandbox image %s", image)
            self.client.images.build(path=str(IMAGES_DIR), dockerfile=LOCAL_IMAGES[image], tag=image, rm=True)
        else:
            log.info("Pulling sandbox image %s", image)
            self.client.images.pull(image)

    def run(self, repo: Path, command: str, image: str) -> TestResult:
        import requests

        self.ensure_image(image)
        started = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="migration-sandbox-") as tmp:
            os.chmod(tmp, 0o755)  # the container runs as an unprivileged uid
            work = Path(tmp) / "workspace"
            shutil.copytree(repo, work, ignore=COPY_IGNORE)
            container = self.client.containers.run(
                image,
                ["sh", "-c", command],
                working_dir="/workspace",
                volumes={str(work): {"bind": "/workspace", "mode": "rw"}},
                network_disabled=not self.network,
                mem_limit=self.mem_limit,
                pids_limit=256,
                cap_drop=["ALL"],
                security_opt=["no-new-privileges"],
                environment={"PYTHONDONTWRITEBYTECODE": "1", "CI": "1", "HOME": "/tmp"},
                user="root" if self.network else None,  # dependency installs need root
                detach=True,
            )
            timed_out = False
            try:
                try:
                    exit_code = container.wait(timeout=self.timeout)["StatusCode"]
                except (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError):
                    timed_out, exit_code = True, 124
                    container.kill()
                output = container.logs(stdout=True, stderr=True).decode("utf-8", errors="replace")
            finally:
                container.remove(force=True)
        if timed_out:
            output += f"\n[sandbox] timed out after {self.timeout}s"
        return _finish(exit_code, output, command, started, timed_out)


class LocalSandbox:
    """Runs tests in a temp copy with the host interpreter. NOT isolated."""

    def __init__(self, timeout: int = 600):
        self.timeout = timeout

    def run(self, repo: Path, command: str, image: str) -> TestResult:
        started = time.monotonic()
        if command.startswith("python "):
            command = f'"{sys.executable}" {command[len("python "):]}'
        with tempfile.TemporaryDirectory(prefix="migration-local-") as tmp:
            work = Path(tmp) / "workspace"
            shutil.copytree(repo, work, ignore=COPY_IGNORE)
            # commands are POSIX-quoted; on Windows route them through Git Bash when available
            bash = shutil.which("bash") if os.name == "nt" else None
            if bash:
                args, shell = [bash, "-c", command.replace(sys.executable, sys.executable.replace("\\", "/"))], False
            else:
                args, shell = command, True
            try:
                proc = subprocess.run(args, shell=shell, cwd=work, capture_output=True, text=True,
                                      timeout=self.timeout, errors="replace")
                return _finish(proc.returncode, proc.stdout + proc.stderr, command, started)
            except subprocess.TimeoutExpired as exc:
                out = (exc.stdout or "") + (exc.stderr or "")
                if isinstance(out, bytes):
                    out = out.decode(errors="replace")
                return _finish(124, out + f"\n[sandbox] timed out after {self.timeout}s", command, started, True)
