"""Command line interface: `codemigrate --help`."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

import typer
from dotenv import load_dotenv
from rich.console import Console
from rich.logging import RichHandler
from rich.table import Table

from .config import get_settings
from .ingestion.graph import RepoIndex
from .transforms.recipes import RECIPES, Recipe, custom_recipe, get_recipe

load_dotenv()  # exports LANGCHAIN_* so LangSmith tracing picks them up

app = typer.Typer(add_completion=False, help="AI Codebase Migration Agent (DeepSeek + LangGraph + Tree-Sitter + Docker).")
console = Console()


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, format="%(message)s",
                        handlers=[RichHandler(console=console, show_path=False, markup=False)])
    for noisy in ("httpx", "httpcore", "openai", "urllib3", "docker", "neo4j", "github"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _resolve_recipe(recipe: str, custom_from: str | None, custom_to: str | None, language: str | None,
                    instructions: str) -> Recipe:
    if recipe == "custom":
        if not (custom_from and custom_to and language):
            raise typer.BadParameter("custom recipe needs --from, --to and --language")
        return custom_recipe(language, custom_from, custom_to, instructions)
    return get_recipe(recipe)


def _resolve_repo(repo: str) -> Path:
    settings = get_settings()
    if repo.startswith(("https://", "git@", "http://")):
        from .vcs.git import clone

        name = repo.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
        return clone(repo, settings.workspace_dir.resolve() / "repos" / name, settings.github_token)
    path = Path(repo).resolve()
    if not path.is_dir():
        raise typer.BadParameter(f"{repo} is not a directory or git URL")
    return path


@app.command()
def recipes() -> None:
    """List built-in migration recipes."""
    table = Table("name", "language", "migration", "codemods")
    for r in RECIPES.values():
        table.add_row(r.name, r.language, r.description, ", ".join(c.__name__ for c in r.codemods))
    table.add_row("custom", "python|javascript", "--from X --to Y (LLM only)", "-")
    console.print(table)


@app.command()
def check() -> None:
    """Verify the DeepSeek API key and Docker connectivity."""
    from .llm import ask, get_llm

    settings = get_settings()
    try:
        reply = ask(get_llm(settings), "Reply with the single word: pong", "ping")
        console.print(f"[green]DeepSeek OK[/] ({settings.deepseek_model}): {reply.strip()[:40]}")
    except Exception as exc:
        console.print(f"[red]DeepSeek FAILED:[/] {exc}")
    try:
        import docker

        docker.from_env().ping()
        console.print("[green]Docker OK[/]")
    except Exception as exc:
        console.print(f"[yellow]Docker unavailable:[/] {exc} (use --local-sandbox for unisolated runs)")


@app.command()
def index(
    repo: str = typer.Argument(..., help="Local path or git URL"),
    language: Optional[str] = typer.Option(None, help="python | javascript"),
    neo4j: bool = typer.Option(False, "--neo4j", help="Also sync the graph into Neo4j (NEO4J_URI)"),
    mermaid: bool = typer.Option(False, "--mermaid", help="Print the dependency graph as a Mermaid diagram"),
    verbose: bool = typer.Option(False, "-v"),
) -> None:
    """Parse the repo with Tree-Sitter and show its dependency layers."""
    _setup_logging(verbose)
    if mermaid:  # keep stdout pipeable: `codemigrate index . --mermaid > deps.mmd`
        logging.getLogger().setLevel(logging.WARNING)
    settings = get_settings()
    path = _resolve_repo(repo)
    idx = RepoIndex.build(path, language)
    if mermaid:
        from .preview import to_mermaid

        typer.echo(to_mermaid(idx), nl=False)
        return
    console.print(idx.summary())
    for i, layer in enumerate(idx.migration_layers(), 1):
        console.print(f"[bold]Layer {i}[/]: {', '.join(layer)}")
    if neo4j:
        if not settings.neo4j_uri:
            raise typer.BadParameter("NEO4J_URI is not set")
        idx.sync_to_neo4j(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password, project=path.name)
        console.print("[green]Synced to Neo4j[/]")


def _build_runtime(repo: str, recipe: Recipe, *, use_llm: bool, local_sandbox: bool, use_git: bool, **opts):
    from .llm import get_llm
    from .runtime import RunLogger, RunOptions, Runtime
    from .sandbox.runner import DockerSandbox, LocalSandbox
    from .vcs.git import GitRepo, PullRequestClient, github_slug

    settings = get_settings()
    path = _resolve_repo(repo)
    git = GitRepo(path) if use_git else None
    if git and git.is_dirty() and not opts.pop("allow_dirty", False):
        raise typer.BadParameter(f"{path} has uncommitted changes; commit/stash them or pass --allow-dirty")
    opts.pop("allow_dirty", None)

    if local_sandbox:
        sandbox, baseline = LocalSandbox(settings.sandbox_timeout), None
    else:
        try:
            sandbox = DockerSandbox(settings.sandbox_timeout, settings.sandbox_mem_limit, settings.sandbox_network)
            sandbox.client.ping()
        except Exception as exc:
            raise typer.BadParameter(f"Docker is not reachable ({exc}). Start Docker Desktop, "
                                     "or pass --local-sandbox to run tests on the host without isolation.") from None
        baseline = sandbox

    llm = reasoning = None
    if use_llm:
        llm = get_llm(settings)
        reasoning = get_llm(settings, reasoning=True) if settings.use_reasoner_for_healing else None

    prs = None
    if git and settings.github_token and (slug := github_slug(git.remote_url())):
        prs = PullRequestClient(settings.github_token, slug)

    return Runtime(
        settings=settings, recipe=recipe, repo=path, index=RepoIndex.build(path, recipe.language),
        sandbox=sandbox, baseline_sandbox=baseline, logger=RunLogger(settings.workspace_dir.resolve()),
        options=RunOptions(max_heal_attempts=settings.max_heal_attempts, **opts),
        llm=llm, reasoning_llm=reasoning, git=git, prs=prs,
    )


@app.command()
def plan(
    repo: str = typer.Argument(..., help="Local path or git URL"),
    recipe: str = typer.Option("py2to3", "--recipe", "-r"),
    no_llm: bool = typer.Option(False, "--no-llm", help="Deterministic plan only"),
    instructions: str = typer.Option("", "--instructions", "-i"),
    custom_from: Optional[str] = typer.Option(None, "--from"),
    custom_to: Optional[str] = typer.Option(None, "--to"),
    language: Optional[str] = typer.Option(None, "--language"),
) -> None:
    """Show the dependency-ordered migration plan without changing anything."""
    from .agents.planner import plan as make_plan

    _setup_logging(False)
    r = _resolve_recipe(recipe, custom_from, custom_to, language, instructions)
    rt = _build_runtime(repo, r, use_llm=not no_llm, local_sandbox=True, use_git=False,
                        extra_instructions=instructions)
    steps, notes = make_plan(rt)
    if notes:
        console.print(f"[bold]Global notes:[/] {notes}\n")
    for s in steps:
        console.print(f"[bold cyan]Step {s['id']}[/] {s['name']}")
        if s["notes"]:
            console.print(f"   [dim]{s['notes']}[/]")
        for f in s["files"]:
            tag = r" \[test]" if f in s["tests"] else ""
            console.print(f"   - {f}{tag}")


@app.command()
def preview(
    repo: str = typer.Argument(..., help="Local path or git URL"),
    recipe: str = typer.Option("py2to3", "--recipe", "-r", help="py2to3 | cjs2esm"),
    files: Optional[list[str]] = typer.Option(None, "--file", "-f", help="Only preview these files (repeatable)"),
    show_diff: bool = typer.Option(True, "--diff/--no-diff", help="Print the unified diff"),
    patch: Optional[Path] = typer.Option(None, "--patch", help="Also write the diff to this .patch file"),
) -> None:
    """Dry run: show what the deterministic codemods change. No LLM, Docker or git needed."""
    from rich.syntax import Syntax

    from .preview import preview_codemods, to_patch

    if recipe == "custom":
        raise typer.BadParameter("the custom recipe is LLM-only, so there is nothing to preview")
    r = get_recipe(recipe)
    path = _resolve_repo(repo)
    previews = preview_codemods(RepoIndex.build(path, r.language), r, files)

    if show_diff:
        for p in previews:
            if p.changed:
                console.print(Syntax(p.diff(), "diff", theme="ansi_dark", word_wrap=True))

    table = Table("layer", "file", "+/-", "status", "left for the LLM pass")
    for p in previews:
        added, removed = p.line_counts()
        status = "[red]error[/]" if p.error else ("[green]rewritten[/]" if p.changed else "[dim]unchanged[/]")
        todo = p.error or "; ".join(p.notes) or "-"
        table.add_row(str(p.layer), p.path, f"+{added}/-{removed}", status, todo)
    console.print(table)

    changed = sum(p.changed for p in previews)
    pending = sum(p.needs_llm for p in previews)
    console.print(f"[bold]{changed}/{len(previews)}[/] files rewritten by codemods; "
                  f"[bold]{pending}[/] still need the LLM pass. Nothing was written to {path}.")
    if patch:
        patch.write_text(to_patch(previews), encoding="utf-8")
        console.print(f"Patch written to {patch}")


@app.command()
def run(
    repo: str = typer.Argument(..., help="Local path or git URL"),
    recipe: str = typer.Option("py2to3", "--recipe", "-r", help="py2to3 | cjs2esm | custom"),
    instructions: str = typer.Option("", "--instructions", "-i", help="Extra migration rules for the LLM"),
    custom_from: Optional[str] = typer.Option(None, "--from", help="custom recipe: source stack"),
    custom_to: Optional[str] = typer.Option(None, "--to", help="custom recipe: target stack"),
    language: Optional[str] = typer.Option(None, "--language", help="custom recipe: python | javascript"),
    no_llm: bool = typer.Option(False, "--no-llm", help="Deterministic codemods only (no DeepSeek calls)"),
    no_tests: bool = typer.Option(False, "--no-generate-tests", help="Skip the TDD baseline test generation"),
    no_baseline: bool = typer.Option(False, "--no-baseline", help="Don't validate generated tests on legacy code"),
    no_pr: bool = typer.Option(False, "--no-pr", help="Commit to local branches only"),
    no_git: bool = typer.Option(False, "--no-git", help="Edit files in place without branches/commits"),
    local_sandbox: bool = typer.Option(False, "--local-sandbox", help="Run tests on the host (NOT isolated)"),
    continue_on_failure: bool = typer.Option(False, "--continue-on-failure"),
    allow_dirty: bool = typer.Option(False, "--allow-dirty"),
    max_workers: int = typer.Option(4, "--workers", help="Parallel LLM calls per step"),
    verbose: bool = typer.Option(False, "-v"),
) -> None:
    """Run the full agentic migration loop."""
    from .workflow import build_workflow, render_report

    _setup_logging(verbose)
    r = _resolve_recipe(recipe, custom_from, custom_to, language, instructions)
    rt = _build_runtime(
        repo, r, use_llm=not no_llm, local_sandbox=local_sandbox, use_git=not no_git,
        generate_tests=not no_tests, baseline=not no_baseline, open_prs=not no_pr,
        continue_on_failure=continue_on_failure, extra_instructions=instructions, max_workers=max_workers,
        allow_dirty=allow_dirty,
    )
    console.print(f"[bold]Migrating[/] {rt.repo} ({r.description}) - {rt.index.summary()}")
    final = build_workflow(rt).invoke({"events": []}, config={"recursion_limit": 10_000})
    report = render_report(rt, final)
    report_path = rt.logger.write("report.md", report)
    console.print(report)
    console.print(f"Report: {report_path}\nEvent log: {rt.logger.path}")
    raise typer.Exit(0 if final.get("status") == "completed" else 1)


@app.command("build-sandbox")
def build_sandbox() -> None:
    """Build the Docker sandbox images (Python 3 target + Python 2 baseline)."""
    from .sandbox.runner import LOCAL_IMAGES, DockerSandbox

    _setup_logging(False)
    sandbox = DockerSandbox()
    for image in LOCAL_IMAGES:
        sandbox.ensure_image(image)
        console.print(f"[green]ready[/] {image}")


if __name__ == "__main__":
    app()
