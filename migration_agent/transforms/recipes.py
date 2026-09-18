"""Migration recipes: deterministic codemods + LLM guidance + test/sandbox setup."""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from typing import Callable

from ..ingestion.parser import has_syntax_error
from .js_codemods import cjs2esm_codemod
from .python_codemods import py2to3_codemod

Codemod = Callable[[str, str, object], str]  # (rel_path, source, RepoIndex | None) -> source


def _validate_py3(source: str) -> str | None:
    try:
        ast.parse(source)
    except SyntaxError as exc:
        return f"SyntaxError line {exc.lineno}: {exc.msg}"
    return None


def _validate_js(source: str) -> str | None:
    return "JavaScript parse error (tree-sitter)" if has_syntax_error(source, "javascript") else None


@dataclass
class Recipe:
    name: str
    language: str  # python | javascript
    source_desc: str
    target_desc: str
    guidelines: str
    codemods: list[Codemod] = field(default_factory=list)
    validate: Callable[[str], str | None] = _validate_py3
    sandbox_image: str = "codemigrate-sandbox-py:latest"
    # command run inside the sandbox; {tests} is replaced by the test paths
    test_command: str = "python -m pytest -q -p no:cacheprovider {tests}"
    # optional image to run baseline tests against the *legacy* code
    baseline_image: str | None = None
    baseline_test_command: str | None = None
    test_file_template: str = "tests/migration_generated/test_{stem}_baseline.py"

    @property
    def description(self) -> str:
        return f"{self.source_desc} -> {self.target_desc}"


PY2TO3 = Recipe(
    name="py2to3",
    language="python",
    source_desc="Python 2.7",
    target_desc="Python 3.10+",
    guidelines="""\
- Integer division: `/` between ints was floor division in Python 2. Use `//` where integer semantics are intended.
- dict.keys()/values()/items(), map(), filter(), zip() return views/iterators: wrap in list() where the result is indexed, mutated during iteration, or reused.
- str/bytes: Python 2 `str` is bytes. Decide per usage; network/file binary data stays bytes, text becomes str. Add encoding= to open() for text files.
- urllib/urllib2/urlparse moved to urllib.request / urllib.parse / urllib.error.
- `.next()` -> `next(obj)`; `__nonzero__` -> `__bool__`; `__unicode__` -> `__str__`; `__cmp__`/`cmp=` -> key functions / functools.cmp_to_key.
- sorted()/list.sort() with mixed types raise TypeError in Python 3.
- Implicit relative imports (`import sibling`) must become explicit (`from . import sibling`) inside packages.
- Keep behavior identical. Do not refactor, rename public APIs, or reformat unrelated code.""",
    codemods=[py2to3_codemod],
    validate=_validate_py3,
    baseline_image="codemigrate-sandbox-py2:latest",
    baseline_test_command="python -m pytest -q -p no:cacheprovider {tests}",
)

CJS2ESM = Recipe(
    name="cjs2esm",
    language="javascript",
    source_desc="CommonJS (require/module.exports)",
    target_desc="ES Modules (import/export)",
    guidelines="""\
- Replace every remaining require()/module.exports/exports usage with static import/export.
- Relative import specifiers must include the file extension (e.g. './util.js').
- Dynamic/conditional require() -> `await import()` or createRequire(import.meta.url) when the file must stay synchronous.
- JSON imports: use `createRequire(import.meta.url)` or `import data from './x.json' with { type: 'json' }`.
- __dirname/__filename -> derived from import.meta.url.
- Keep default vs named export shapes consistent with how callers import the module.
- Do not refactor unrelated code or change formatting.""",
    codemods=[cjs2esm_codemod],
    validate=_validate_js,
    sandbox_image="node:22-slim",
    test_command="node --test {tests}",
    baseline_image="node:22-slim",
    baseline_test_command="node --test {tests}",
    test_file_template="test/migration_generated/{stem}.baseline.test.mjs",
)


def custom_recipe(language: str, source_desc: str, target_desc: str, guidelines: str) -> Recipe:
    """LLM-only recipe, e.g. Flask -> FastAPI or Express 4 -> 5."""
    base = PY2TO3 if language == "python" else CJS2ESM
    return Recipe(
        name="custom",
        language=language,
        source_desc=source_desc,
        target_desc=target_desc,
        guidelines=guidelines or "- Keep behavior identical. Do not refactor unrelated code.",
        codemods=[],
        validate=base.validate,
        sandbox_image=base.sandbox_image,
        test_command=base.test_command,
        test_file_template=base.test_file_template,
    )


RECIPES: dict[str, Recipe] = {r.name: r for r in (PY2TO3, CJS2ESM)}


def get_recipe(name: str) -> Recipe:
    try:
        return RECIPES[name]
    except KeyError:
        raise ValueError(f"Unknown recipe {name!r}. Available: {', '.join(RECIPES)} (or use --custom)") from None
