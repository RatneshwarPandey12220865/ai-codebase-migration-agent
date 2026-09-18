"""Git operations and GitHub pull requests (one stacked PR per migration step)."""

from __future__ import annotations

import logging
import re
import subprocess
from pathlib import Path
from urllib.parse import urlparse

log = logging.getLogger(__name__)


class GitError(RuntimeError):
    pass


def _git(cwd: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, errors="replace")
    if check and proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout.strip()


def clone(url: str, dest: Path, token: str = "") -> Path:
    """Clone a GitHub/GitLab URL (token injected for private HTTPS repos)."""
    if dest.exists():
        log.info("Reusing existing clone at %s", dest)
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    clone_url = url
    if token and url.startswith("https://"):
        parsed = urlparse(url)
        clone_url = parsed._replace(netloc=f"x-access-token:{token}@{parsed.netloc}").geturl()
    proc = subprocess.run(["git", "clone", clone_url, str(dest)], capture_output=True, text=True)
    if proc.returncode != 0:
        raise GitError(f"git clone failed: {proc.stderr.replace(token, '***') if token else proc.stderr}")
    return dest


def slugify(text: str, max_len: int = 40) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:max_len].strip("-") or "step"


class GitRepo:
    def __init__(self, path: Path):
        self.path = path
        if not (path / ".git").exists():
            _git(path, "init", "-q")
            _git(path, "add", "-A")
            _git(path, "-c", "user.name=Migration Agent", "-c", "user.email=agent@localhost",
                 "commit", "-q", "-m", "Initial snapshot before migration", "--allow-empty")

    def is_dirty(self) -> bool:
        return bool(_git(self.path, "status", "--porcelain"))

    def current_branch(self) -> str:
        return _git(self.path, "rev-parse", "--abbrev-ref", "HEAD")

    def checkout_new(self, branch: str, base: str) -> None:
        _git(self.path, "checkout", "-q", "-B", branch, base)

    def checkout(self, branch: str) -> None:
        _git(self.path, "checkout", "-q", branch)

    def commit(self, files: list[str], message: str) -> str | None:
        existing = [f for f in files if (self.path / f).exists()]
        if existing:
            _git(self.path, "add", "--", *existing)
        if not _git(self.path, "diff", "--cached", "--name-only"):
            return None
        env_args = []
        if not _git(self.path, "config", "user.email", check=False):
            env_args = ["-c", "user.name=Migration Agent", "-c", "user.email=agent@localhost"]
        _git(self.path, *env_args, "commit", "-q", "-m", message)
        return _git(self.path, "rev-parse", "HEAD")

    def diff_stat(self, base: str) -> str:
        return _git(self.path, "diff", "--stat", f"{base}...HEAD", check=False)

    def restore(self, files: list[str]) -> None:
        """Discard uncommitted changes to files (and delete untracked ones)."""
        for f in files:
            tracked = _git(self.path, "ls-files", "--", f, check=False)
            if tracked:
                _git(self.path, "checkout", "-q", "--", f)
            elif (self.path / f).exists():
                (self.path / f).unlink()

    def remote_url(self) -> str | None:
        return _git(self.path, "remote", "get-url", "origin", check=False) or None

    def push(self, branch: str) -> None:
        _git(self.path, "push", "-q", "-f", "-u", "origin", branch)


def github_slug(remote_url: str | None) -> str | None:
    """'git@github.com:org/repo.git' / 'https://github.com/org/repo' -> 'org/repo'."""
    if not remote_url:
        return None
    m = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?/?$", remote_url)
    return f"{m.group(1)}/{m.group(2)}" if m else None


class PullRequestClient:
    def __init__(self, token: str, slug: str):
        from github import Auth, Github

        self.repo = Github(auth=Auth.Token(token)).get_repo(slug)

    def open_or_update(self, head: str, base: str, title: str, body: str, draft: bool = False) -> str:
        owner = self.repo.owner.login
        for pr in self.repo.get_pulls(state="open", head=f"{owner}:{head}"):
            pr.edit(title=title, body=body, base=base)
            return pr.html_url
        return self.repo.create_pull(title=title, body=body, head=head, base=base, draft=draft).html_url
