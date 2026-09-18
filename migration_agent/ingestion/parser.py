"""Tree-Sitter based structural extraction (symbols, imports, references).

The Python grammar still understands Python 2 constructs (print/exec statements,
``except X, e``), so legacy code can be indexed before it is migrated.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from tree_sitter import Language, Node, Parser

PY_EXTS = {".py"}
JS_EXTS = {".js", ".mjs", ".cjs", ".jsx"}
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".tox", "dist", "build", ".migration_workspace"}


@lru_cache
def get_language(name: str) -> Language:
    if name == "python":
        import tree_sitter_python as mod
    elif name == "javascript":
        import tree_sitter_javascript as mod
    else:
        raise ValueError(f"Unsupported language: {name}")
    return Language(mod.language())


def get_parser(name: str) -> Parser:
    return Parser(get_language(name))


def detect_language(path: str | Path) -> str | None:
    suffix = Path(path).suffix
    if suffix in PY_EXTS:
        return "python"
    if suffix in JS_EXTS:
        return "javascript"
    return None


def is_test_path(path: str) -> bool:
    p = Path(path)
    name = p.name
    return (
        name.startswith("test_")
        or name.endswith("_test.py")
        or ".test." in name
        or ".spec." in name
        or name == "conftest.py"
        or any(part in {"tests", "test", "__tests__"} for part in p.parts[:-1])
    )


@dataclass
class Symbol:
    name: str
    kind: str  # function | class | method | variable
    signature: str
    start_line: int
    end_line: int
    references: set[str] = field(default_factory=set)
    parent: str | None = None

    @property
    def qualified_name(self) -> str:
        return f"{self.parent}.{self.name}" if self.parent else self.name


@dataclass
class ImportRef:
    module: str  # dotted module (python) or specifier (javascript)
    names: list[str] = field(default_factory=list)
    level: int = 0  # python relative-import depth
    line: int = 0


@dataclass
class FileInfo:
    path: str  # posix path relative to repo root
    language: str
    symbols: list[Symbol] = field(default_factory=list)
    imports: list[ImportRef] = field(default_factory=list)
    has_syntax_error: bool = False
    loc: int = 0

    @property
    def is_test(self) -> bool:
        return is_test_path(self.path)

    @property
    def public_symbols(self) -> list[Symbol]:
        return [s for s in self.symbols if not s.name.startswith("_") and s.kind != "method"]


def _text(node: Node) -> str:
    return node.text.decode("utf-8", errors="replace")


def _identifiers(node: Node) -> set[str]:
    out: set[str] = set()
    stack = [node]
    while stack:
        n = stack.pop()
        if n.type in ("identifier", "property_identifier", "shorthand_property_identifier"):
            out.add(_text(n))
        stack.extend(n.children)
    return out


def _signature(node: Node, source: bytes) -> str:
    body = node.child_by_field_name("body")
    end = body.start_byte if body is not None else node.end_byte
    sig = source[node.start_byte:end].decode("utf-8", errors="replace").strip()
    return " ".join(sig.rstrip(":{").split())


# --------------------------------------------------------------------- python
def _py_definitions(node: Node, source: bytes, parent: str | None, out: list[Symbol]) -> None:
    for child in node.children:
        target = child
        if child.type == "decorated_definition":
            target = child.child_by_field_name("definition") or child
        if target.type not in ("function_definition", "class_definition"):
            continue
        name = _text(target.child_by_field_name("name"))
        kind = "class" if target.type == "class_definition" else ("method" if parent else "function")
        body = target.child_by_field_name("body")
        sym = Symbol(
            name=name,
            kind=kind,
            signature=_signature(target, source),
            start_line=child.start_point[0] + 1,
            end_line=child.end_point[0] + 1,
            references=_identifiers(body) if body is not None else set(),
            parent=parent,
        )
        out.append(sym)
        if kind == "class" and body is not None:
            _py_definitions(body, source, name, out)


def _py_imports(root: Node) -> list[ImportRef]:
    refs: list[ImportRef] = []
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "import_statement":
            for child in node.children_by_field_name("name"):
                dotted = child.child_by_field_name("name") if child.type == "aliased_import" else child
                refs.append(ImportRef(module=_text(dotted), line=node.start_point[0] + 1))
        elif node.type == "import_from_statement":
            module_node = node.child_by_field_name("module_name")
            level, module = 0, ""
            if module_node is not None and module_node.type == "relative_import":
                for c in module_node.children:
                    if c.type == "import_prefix":
                        level = _text(c).count(".")
                    elif c.type == "dotted_name":
                        module = _text(c)
            elif module_node is not None:
                module = _text(module_node)
            names = []
            for c in node.children_by_field_name("name"):
                dotted = c.child_by_field_name("name") if c.type == "aliased_import" else c
                names.append(_text(dotted))
            if any(c.type == "wildcard_import" for c in node.children):
                names.append("*")
            refs.append(ImportRef(module=module, names=names, level=level, line=node.start_point[0] + 1))
        else:
            stack.extend(node.children)
    return sorted(refs, key=lambda r: r.line)


# ----------------------------------------------------------------- javascript
def _string_value(node: Node) -> str | None:
    if node.type != "string":
        return None
    return "".join(_text(c) for c in node.children if c.type == "string_fragment")


def _js_imports(root: Node) -> list[ImportRef]:
    refs: list[ImportRef] = []
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type in ("import_statement", "export_statement"):
            src = node.child_by_field_name("source")
            if src is not None and (spec := _string_value(src)) is not None:
                refs.append(ImportRef(module=spec, line=node.start_point[0] + 1))
        elif node.type == "call_expression":
            fn = node.child_by_field_name("function")
            args = node.child_by_field_name("arguments")
            if fn is not None and fn.type in ("identifier", "import") and _text(fn) in ("require", "import") and args:
                strings = [c for c in args.children if c.type == "string"]
                if strings and (spec := _string_value(strings[0])) is not None:
                    refs.append(ImportRef(module=spec, line=node.start_point[0] + 1))
        stack.extend(node.children)
    return sorted(refs, key=lambda r: r.line)


def _js_definitions(root: Node, source: bytes) -> list[Symbol]:
    out: list[Symbol] = []

    def visit(node: Node, parent: str | None) -> None:
        for child in node.children:
            target = child
            if child.type == "export_statement":
                target = child.child_by_field_name("declaration") or child
            if target.type in ("function_declaration", "generator_function_declaration", "class_declaration"):
                name_node = target.child_by_field_name("name")
                if name_node is None:
                    continue
                kind = "class" if target.type == "class_declaration" else "function"
                body = target.child_by_field_name("body")
                out.append(Symbol(_text(name_node), kind, _signature(target, source), child.start_point[0] + 1,
                                  child.end_point[0] + 1, _identifiers(body) if body else set(), parent))
                if kind == "class" and body is not None:
                    for m in body.children:
                        if m.type == "method_definition":
                            mb = m.child_by_field_name("body")
                            out.append(Symbol(_text(m.child_by_field_name("name")), "method", _signature(m, source),
                                              m.start_point[0] + 1, m.end_point[0] + 1,
                                              _identifiers(mb) if mb else set(), _text(name_node)))
            elif target.type in ("lexical_declaration", "variable_declaration"):
                for decl in target.children:
                    if decl.type != "variable_declarator":
                        continue
                    name_node, value = decl.child_by_field_name("name"), decl.child_by_field_name("value")
                    if name_node is None or name_node.type != "identifier" or value is None:
                        continue
                    if value.type in ("arrow_function", "function_expression", "function", "class"):
                        body = value.child_by_field_name("body")
                        sig = f"{_text(name_node)} = {_signature(value, source)}"
                        out.append(Symbol(_text(name_node), "function", sig, child.start_point[0] + 1,
                                          child.end_point[0] + 1, _identifiers(body) if body else set(), parent))

    visit(root, None)
    return out


def parse_source(path: str, source: bytes, language: str) -> FileInfo:
    tree = get_parser(language).parse(source)
    root = tree.root_node
    info = FileInfo(path=path, language=language, has_syntax_error=root.has_error, loc=source.count(b"\n") + 1)
    if language == "python":
        _py_definitions(root, source, None, info.symbols)
        info.imports = _py_imports(root)
    else:
        info.symbols = _js_definitions(root, source)
        info.imports = _js_imports(root)
    return info


def has_syntax_error(source: str, language: str) -> bool:
    return get_parser(language).parse(source.encode("utf-8")).root_node.has_error


def iter_source_files(repo_root: Path, language: str | None = None):
    """Yield (relative posix path, language) for every supported source file."""
    for path in sorted(repo_root.rglob("*")):
        rel = path.relative_to(repo_root)
        if any(part in SKIP_DIRS for part in rel.parts) or not path.is_file():
            continue
        lang = detect_language(path)
        if lang and (language is None or lang == language):
            yield rel.as_posix(), lang
