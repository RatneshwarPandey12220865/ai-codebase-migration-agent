"""Deterministic Python 2 -> 3 codemods.

Two stages:
  1. Tree-Sitter (tolerates Python 2 syntax): rewrites constructs that make a
     file unparseable under Python 3 (print/exec statements, ``except X, e``,
     ``raise E, msg``, ``<>``, backticks, ``0777``/``10L`` literals).
  2. LibCST (needs Python 3 syntax, preserves comments/formatting): semantic
     renames such as moved stdlib modules, ``iteritems``, ``has_key``, ``xrange``.

Whatever these rules cannot express safely (integer division, bytes/str,
``dict.keys()`` views, ``urllib2`` splits...) is left to the LLM.
"""

from __future__ import annotations

import logging
import re

import libcst as cst
from libcst.helpers import get_full_name_for_node
from tree_sitter import Node

from ..ingestion.parser import get_parser
from .edits import ByteEdit, apply_byte_edits

log = logging.getLogger(__name__)


# --------------------------------------------------------------- stage 1: TS
def _t(node: Node) -> str:
    return node.text.decode("utf-8")


def _print_edit(node: Node) -> ByteEdit:
    chevron = next((c for c in node.children if c.type == "chevron"), None)
    args = [c for c in node.named_children if c.type not in ("chevron", "comment")]
    arg_texts = [_t(a) for a in args]
    if len(args) == 1 and args[0].type == "parenthesized_expression":
        arg_texts = [_t(args[0])[1:-1]]
    trailing_comma = node.children[-1].type == ","
    parts = list(arg_texts)
    if trailing_comma:
        parts.append('end=" "')
    if chevron is not None:
        target = [c for c in chevron.named_children]
        if target:
            parts.append(f"file={_t(target[0])}")
    return ByteEdit(node.start_byte, node.end_byte, f"print({', '.join(parts)})".encode())


def _exec_edit(node: Node) -> ByteEdit:
    args = [_t(c) for c in node.named_children if c.type != "comment"]
    return ByteEdit(node.start_byte, node.end_byte, f"exec({', '.join(args)})".encode())


def _integer_edit(node: Node) -> ByteEdit | None:
    text = _t(node)
    new = text
    if re.fullmatch(r"[0-9a-fA-FxX]+[lL]", text):
        new = text[:-1]
    if re.fullmatch(r"0[0-7]+", new):
        new = "0o" + new[1:]
    return ByteEdit(node.start_byte, node.end_byte, new.encode()) if new != text else None


def py2_syntax_pass(source: str) -> str:
    src = source.encode("utf-8")
    tree = get_parser("python").parse(src)
    edits: list[ByteEdit] = []
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        kind = node.type
        if kind == "print_statement":
            edits.append(_print_edit(node))
            continue
        if kind == "exec_statement":
            edits.append(_exec_edit(node))
            continue
        if kind == "expression_statement" and node.child_count == 1 and _t(node) == "print":
            edits.append(ByteEdit(node.start_byte, node.end_byte, b"print()"))
        elif kind == "except_clause":
            kids = node.children
            if len(kids) >= 4 and kids[2].type == "," and kids[3].type == "identifier":
                edits.append(ByteEdit(kids[1].end_byte, kids[3].start_byte, b" as "))
        elif kind == "raise_statement":
            exprs = [c for c in node.named_children if c.type == "expression_list"]
            if exprs:
                items = [_t(c) for c in exprs[0].named_children]
                if len(items) == 2:
                    new = f"raise {items[0]}({items[1]})"
                elif len(items) == 3:
                    new = f"raise {items[0]}({items[1]}).with_traceback({items[2]})"
                else:
                    new = None
                if new:
                    edits.append(ByteEdit(node.start_byte, node.end_byte, new.encode()))
                    continue
        elif kind == "<>":
            edits.append(ByteEdit(node.start_byte, node.end_byte, b"!="))
        elif kind == "string" and node.children and _t(node.children[0]) == "`":
            inner = src[node.children[0].end_byte:node.children[-1].start_byte].decode()
            edits.append(ByteEdit(node.start_byte, node.end_byte, f"repr({inner})".encode()))
            continue
        elif kind == "integer":
            if (edit := _integer_edit(node)) is not None:
                edits.append(edit)
        stack.extend(node.children)
    return apply_byte_edits(src, edits).decode("utf-8") if edits else source


# ------------------------------------------------------------ stage 2: LibCST
MODULE_RENAMES = {
    "ConfigParser": "configparser",
    "Queue": "queue",
    "cPickle": "pickle",
    "cStringIO": "io",
    "StringIO": "io",
    "SocketServer": "socketserver",
    "__builtin__": "builtins",
    "copy_reg": "copyreg",
    "Tkinter": "tkinter",
    "tkMessageBox": "tkinter.messagebox",
    "httplib": "http.client",
    "urlparse": "urllib.parse",
    "HTMLParser": "html.parser",
    "htmlentitydefs": "html.entities",
    "cookielib": "http.cookiejar",
    "Cookie": "http.cookies",
    "BaseHTTPServer": "http.server",
    "SimpleHTTPServer": "http.server",
    "xmlrpclib": "xmlrpc.client",
    "thread": "_thread",
    "dummy_thread": "_dummy_thread",
    "repr": "reprlib",
    "anydbm": "dbm",
    "UserDict": "collections",
    "UserList": "collections",
    "UserString": "collections",
}
CALL_RENAMES = {"xrange": "range", "raw_input": "input", "unichr": "chr", "unicode": "str", "long": "int",
                "basestring": "str", "intern": "sys.intern", "reduce": "functools.reduce"}
TYPE_RENAMES = {"basestring": "str", "unicode": "str", "long": "int"}
METHOD_RENAMES = {"iteritems": "items", "itervalues": "values", "iterkeys": "keys"}
FUTURE_NOOPS = {"print_function", "division", "absolute_import", "unicode_literals", "with_statement",
                "generators", "nested_scopes", "generator_stop"}


def _dotted(name: str) -> cst.BaseExpression:
    return cst.parse_expression(name)


def _strip_parens(node: cst.BaseExpression) -> cst.BaseExpression:
    if isinstance(node, cst.Comparison) and node.lpar and len(node.comparisons) == 1 \
            and isinstance(node.comparisons[0].operator, (cst.In, cst.NotIn)):
        return node.with_changes(lpar=[], rpar=[])
    return node


class Py2To3Transformer(cst.CSTTransformer):
    def __init__(self) -> None:
        super().__init__()
        self.needs_imports: set[str] = set()

    # imports ------------------------------------------------------------
    def leave_Import(self, original_node, updated_node):
        names = []
        for alias in updated_node.names:
            old = get_full_name_for_node(alias.name)
            if old in MODULE_RENAMES:
                new = MODULE_RENAMES[old]
                # `import ConfigParser` -> `import configparser as ConfigParser` keeps call sites valid
                asname = alias.asname or cst.AsName(name=cst.Name(old))
                if asname and get_full_name_for_node(asname.name) == new:
                    asname = None
                alias = alias.with_changes(name=_dotted(new), asname=asname)
            names.append(alias)
        return updated_node.with_changes(names=names)

    def leave_ImportFrom(self, original_node, updated_node):
        if updated_node.relative or updated_node.module is None:
            return updated_node
        module = get_full_name_for_node(updated_node.module)
        if module == "__future__" and not isinstance(updated_node.names, cst.ImportStar):
            keep = [a for a in updated_node.names if get_full_name_for_node(a.name) not in FUTURE_NOOPS]
            if not keep:
                return cst.RemoveFromParent()
            keep[-1] = keep[-1].with_changes(comma=cst.MaybeSentinel.DEFAULT)
            return updated_node.with_changes(names=keep)
        if module in MODULE_RENAMES:
            return updated_node.with_changes(module=_dotted(MODULE_RENAMES[module]))
        return updated_node

    # expressions -------------------------------------------------------
    def leave_Attribute(self, original_node, updated_node):
        if get_full_name_for_node(updated_node) in ("sys.maxint",):
            return updated_node.with_changes(attr=cst.Name("maxsize"))
        return updated_node

    def leave_Call(self, original_node, updated_node):
        func = updated_node.func
        if isinstance(func, cst.Attribute):
            attr = func.attr.value
            if attr == "has_key" and len(updated_node.args) == 1:
                return cst.Comparison(
                    left=updated_node.args[0].value,
                    comparisons=[cst.ComparisonTarget(operator=cst.In(), comparator=func.value)],
                    lpar=[cst.LeftParen()], rpar=[cst.RightParen()],
                )
            if attr in METHOD_RENAMES and not updated_node.args:
                return updated_node.with_changes(func=func.with_changes(attr=cst.Name(METHOD_RENAMES[attr])))
            return updated_node
        if not isinstance(func, cst.Name):
            return updated_node
        if func.value in CALL_RENAMES:
            new = CALL_RENAMES[func.value]
            if new.startswith(("sys.", "functools.")):
                self.needs_imports.add(new.split(".")[0])
            return updated_node.with_changes(func=_dotted(new))
        if func.value in ("isinstance", "issubclass") and len(updated_node.args) == 2:
            type_arg = updated_node.args[1]
            return updated_node.with_changes(args=[updated_node.args[0], type_arg.with_changes(value=self._rename_types(type_arg.value))])
        return updated_node

    def _rename_types(self, node: cst.BaseExpression) -> cst.BaseExpression:
        if isinstance(node, cst.Name) and node.value in TYPE_RENAMES:
            return node.with_changes(value=TYPE_RENAMES[node.value])
        if isinstance(node, cst.Tuple):
            seen, elements = set(), []
            for el in node.elements:
                el = el.with_changes(value=self._rename_types(el.value))
                key = get_full_name_for_node(el.value) or id(el)
                if key not in seen:  # (str, unicode) -> (str,) duplicates removed
                    seen.add(key)
                    elements.append(el)
            if len(elements) == 1:
                return elements[0].value
            elements[-1] = elements[-1].with_changes(comma=cst.MaybeSentinel.DEFAULT)
            return node.with_changes(elements=elements)
        return node

    # statement contexts where `(k in d)` parens are redundant -------------
    def leave_If(self, original_node, updated_node):
        return updated_node.with_changes(test=_strip_parens(updated_node.test))

    def leave_While(self, original_node, updated_node):
        return updated_node.with_changes(test=_strip_parens(updated_node.test))

    def leave_Module(self, original_node, updated_node):
        existing = {
            get_full_name_for_node(alias.name)
            for stmt in updated_node.body if isinstance(stmt, cst.SimpleStatementLine)
            for small in stmt.body if isinstance(small, cst.Import)
            for alias in small.names
        }
        missing = sorted(self.needs_imports - existing)
        if not missing:
            return updated_node
        new_imports = [cst.parse_statement(f"import {m}") for m in missing]
        body = list(updated_node.body)
        insert_at = 0
        for i, stmt in enumerate(body):  # after docstring / __future__ / leading imports
            if isinstance(stmt, cst.SimpleStatementLine) and isinstance(stmt.body[0], (cst.Import, cst.ImportFrom, cst.Expr)):
                insert_at = i + 1
            else:
                break
        return updated_node.with_changes(body=body[:insert_at] + new_imports + body[insert_at:])


def py3_semantic_pass(source: str) -> str:
    module = cst.parse_module(source)
    return module.visit(Py2To3Transformer()).code


def py2to3_codemod(path: str, source: str, index=None) -> str:
    out = source
    for _ in range(3):  # nested constructs (e.g. backticks inside print) need another pass
        new = py2_syntax_pass(out)
        if new == out:
            break
        out = new
    try:
        out = py3_semantic_pass(out)
    except cst.ParserSyntaxError as exc:
        log.warning("LibCST could not parse %s after syntax pass (%s); leaving the rest to the LLM", path, exc.message)
    return out
