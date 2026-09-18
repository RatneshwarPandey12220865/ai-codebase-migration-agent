"""Deterministic CommonJS -> ES Module codemods (Tree-Sitter based).

Handles the mechanical top-level patterns:
  const x = require('./y')          -> import x from './y.js'  (or `import * as x`)
  const { a, b: c } = require('y')  -> import { a, b as c } from 'y'
  require('./side-effect')          -> import './side-effect.js'
  module.exports = { a, b: c }      -> export { a, c as b }
  module.exports = expr             -> export default expr
  exports.name = expr               -> export const name = expr
  'use strict'                      -> removed (modules are strict)
  __dirname / __filename            -> import.meta.url shim

Dynamic requires, conditional exports and the like are left for the LLM.
"""

from __future__ import annotations

import posixpath

from tree_sitter import Node

from ..ingestion.parser import get_parser
from .edits import ByteEdit, apply_byte_edits


def _t(node: Node) -> str:
    return node.text.decode("utf-8")


def _string_value(node: Node | None) -> str | None:
    if node is None or node.type != "string":
        return None
    return "".join(_t(c) for c in node.children if c.type == "string_fragment")


def _require_spec(node: Node | None) -> str | None:
    """Return 'spec' if node is exactly ``require('spec')``."""
    if node is None or node.type != "call_expression":
        return None
    fn, args = node.child_by_field_name("function"), node.child_by_field_name("arguments")
    if fn is None or _t(fn) != "require" or args is None:
        return None
    named = args.named_children
    return _string_value(named[0]) if len(named) == 1 else None


def _is_member(node: Node | None, obj: str, prop: str | None = None) -> bool:
    if node is None or node.type != "member_expression":
        return False
    o, p = node.child_by_field_name("object"), node.child_by_field_name("property")
    return _t(o) == obj and (prop is None or _t(p) == prop)


def _exports_target(left: Node) -> str | None:
    """`exports.x` / `module.exports.x` -> 'x'; `module.exports` -> ''."""
    if _is_member(left, "module", "exports"):
        return ""
    if left.type == "member_expression":
        obj, prop = left.child_by_field_name("object"), left.child_by_field_name("property")
        if prop is not None and (_t(obj) == "exports" or _is_member(obj, "module", "exports")):
            return _t(prop)
    return None


def export_style(source: str) -> str:
    """Classify a module's export shape: 'named', 'default', 'mixed' or 'none'."""
    root = get_parser("javascript").parse(source.encode()).root_node
    named = default = False
    for stmt in root.children:
        if stmt.type == "export_statement":
            if any(c.type == "default" for c in stmt.children):
                default = True
            else:
                named = True
        elif stmt.type == "expression_statement" and stmt.named_children:
            expr = stmt.named_children[0]
            if expr.type != "assignment_expression":
                continue
            target = _exports_target(expr.child_by_field_name("left"))
            if target == "":
                right = expr.child_by_field_name("right")
                if right.type == "object" and _object_is_simple(right):
                    named = True
                else:
                    default = True
            elif target:
                named = True
    if named and default:
        return "mixed"
    return "named" if named else "default" if default else "none"


def _object_is_simple(obj: Node) -> bool:
    for c in obj.named_children:
        if c.type == "shorthand_property_identifier":
            continue
        if c.type == "pair" and c.child_by_field_name("value").type == "identifier" \
                and c.child_by_field_name("key").type == "property_identifier":
            continue
        if c.type == "comment":
            continue
        return False
    return True


def _resolve_local(index, importer: str, spec: str) -> str | None:
    if index is None or not spec.startswith("."):
        return None
    from ..ingestion.graph import JS_RESOLVE_SUFFIXES

    joined = posixpath.normpath(posixpath.join(posixpath.dirname(importer), spec))
    for suffix in JS_RESOLVE_SUFFIXES:
        if joined + suffix in index.files:
            return joined + suffix
    return None


def _esm_specifier(index, importer: str, spec: str) -> str:
    """ESM requires explicit file extensions for relative imports."""
    target = _resolve_local(index, importer, spec)
    if target is None:
        return spec if not spec.startswith(".") or posixpath.splitext(spec)[1] else spec + ".js"
    rel = posixpath.relpath(target, posixpath.dirname(importer) or ".")
    return rel if rel.startswith(".") else "./" + rel


def cjs2esm_codemod(path: str, source: str, index=None) -> str:
    src = source.encode("utf-8")
    root = get_parser("javascript").parse(src).root_node
    edits: list[ByteEdit] = []
    declared = set()
    for stmt in root.children:
        if stmt.type in ("function_declaration", "class_declaration"):
            declared.add(_t(stmt.child_by_field_name("name")))
        elif stmt.type in ("lexical_declaration", "variable_declaration"):
            for d in stmt.named_children:
                if d.type == "variable_declarator" and d.child_by_field_name("name").type == "identifier":
                    declared.add(_t(d.child_by_field_name("name")))

    def target_style(spec: str) -> str:
        target = _resolve_local(index, path, spec)
        if target is None:
            return "default"  # packages/builtins: Node exposes module.exports as default
        return export_style((index.root / target).read_text(encoding="utf-8", errors="replace"))

    for stmt in root.children:
        replace: str | None = None
        if stmt.type == "expression_statement" and stmt.named_children:
            expr = stmt.named_children[0]
            if expr.type == "string" and _string_value(expr) == "use strict":
                replace = ""
            elif (spec := _require_spec(expr)) is not None:
                replace = f"import '{_esm_specifier(index, path, spec)}';"
            elif expr.type == "assignment_expression":
                left, right = expr.child_by_field_name("left"), expr.child_by_field_name("right")
                target = _exports_target(left)
                if target == "":
                    if right.type == "object" and _object_is_simple(right):
                        specs = []
                        for c in right.named_children:
                            if c.type == "shorthand_property_identifier":
                                specs.append(_t(c))
                            elif c.type == "pair":
                                key, val = _t(c.child_by_field_name("key")), _t(c.child_by_field_name("value"))
                                specs.append(key if key == val else f"{val} as {key}")
                        replace = f"export {{ {', '.join(specs)} }};"
                    else:
                        replace = f"export default {_t(right)};"
                elif target:
                    if right.type == "identifier":
                        name = _t(right)
                        replace = f"export {{ {name if name == target else f'{name} as {target}'} }};"
                    elif target not in declared:
                        replace = f"export const {target} = {_t(right)};"
                        declared.add(target)
        elif stmt.type in ("lexical_declaration", "variable_declaration"):
            declarators = [c for c in stmt.named_children if c.type == "variable_declarator"]
            if len(declarators) == 1 and (spec := _require_spec(declarators[0].child_by_field_name("value"))):
                name = declarators[0].child_by_field_name("name")
                esm_spec = _esm_specifier(index, path, spec)
                style = target_style(spec)
                if name.type == "identifier":
                    if style == "named":
                        replace = f"import * as {_t(name)} from '{esm_spec}';"
                    else:
                        replace = f"import {_t(name)} from '{esm_spec}';"
                elif name.type == "object_pattern":
                    specs = []
                    simple = True
                    for c in name.named_children:
                        if c.type == "shorthand_property_identifier_pattern":
                            specs.append(_t(c))
                        elif c.type == "pair_pattern" and c.child_by_field_name("value").type == "identifier":
                            key, val = _t(c.child_by_field_name("key")), _t(c.child_by_field_name("value"))
                            specs.append(key if key == val else f"{key} as {val}")
                        else:
                            simple = False
                    # packages expose named exports via Node's CJS interop; local default exports don't
                    if simple and (style != "default" or not spec.startswith(".")):
                        replace = f"import {{ {', '.join(specs)} }} from '{esm_spec}';"
                    else:
                        alias = "_" + "".join(ch if ch.isalnum() else "_" for ch in posixpath.basename(spec))
                        kind = _t(stmt.children[0])  # const / let / var
                        replace = f"import {alias} from '{esm_spec}';\n{kind} {_t(name)} = {alias};"
        if replace is not None:
            end = stmt.end_byte
            if replace == "" and src[end:end + 1] == b"\n":
                end += 1
            edits.append(ByteEdit(stmt.start_byte, end, replace.encode()))

    out = apply_byte_edits(src, edits).decode("utf-8")

    uses_dirname = "__dirname" in out
    uses_filename = "__filename" in out
    if (uses_dirname or uses_filename) and "import.meta.url" not in out:
        shim = ["import { fileURLToPath } from 'node:url';"]
        if uses_dirname:
            shim.append("import { dirname } from 'node:path';")
        shim.append("const __filename = fileURLToPath(import.meta.url);")
        if uses_dirname:
            shim.append("const __dirname = dirname(__filename);")
        out = "\n".join(shim) + "\n" + out
    return out
