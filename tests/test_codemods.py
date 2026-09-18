import ast

from migration_agent.transforms.edits import (EditApplyError, SearchReplace, apply_search_replace,
                                              parse_search_replace)
from migration_agent.transforms.js_codemods import cjs2esm_codemod, export_style
from migration_agent.transforms.python_codemods import py2to3_codemod

PY2 = '''from __future__ import print_function
import ConfigParser
from StringIO import StringIO
import sys

def f(d, k):
    # keep me
    print "value:", `k`
    print >>sys.stderr, "warn",
    if d.has_key(k):
        for a, b in d.iteritems():
            pass
    try:
        n = 0777 + 10L + sys.maxint
    except (ValueError, TypeError), e:
        raise RuntimeError, "bad"
    if isinstance(k, (str, unicode)):
        return [x for x in xrange(3)] + [reduce(lambda a, b: a + b, [1, 2])]
    return a <> b
'''


def test_py2to3_produces_valid_python3_and_keeps_comments():
    out = py2to3_codemod("m.py", PY2)
    ast.parse(out)
    assert "# keep me" in out
    for expected in ('print("value:", repr(k))', 'print("warn", end=" ", file=sys.stderr)', "if k in d:",
                     "d.items()", "0o777 + 10 + sys.maxsize", "except (ValueError, TypeError) as e:",
                     'raise RuntimeError("bad")', "isinstance(k, str)", "range(3)", "functools.reduce",
                     "import functools", "a != b", "import configparser as ConfigParser", "from io import StringIO"):
        assert expected in out, expected
    assert "__future__" not in out


def test_py2to3_is_idempotent():
    once = py2to3_codemod("m.py", PY2)
    assert py2to3_codemod("m.py", once) == once


def test_cjs2esm_basic():
    src = """'use strict';
const fs = require('fs');
const { join, resolve: res } = require('path');
require('./setup');
function add(a, b) { return a + b; }
const PI = 3.14;
module.exports = { add, PI };
"""
    out = cjs2esm_codemod("lib/x.js", src)
    assert "use strict" not in out
    assert "import fs from 'fs';" in out
    assert "import { join, resolve as res } from 'path';" in out
    assert "import './setup.js';" in out
    assert "export { add, PI };" in out
    assert "require(" not in out


def test_cjs2esm_exports_and_dirname():
    src = "exports.twice = (x) => x * 2;\nmodule.exports.name = 'n';\nconst p = __dirname + '/a';\n"
    out = cjs2esm_codemod("x.js", src)
    assert "export const twice = (x) => x * 2;" in out
    assert "export const name = 'n';" in out
    assert "const __dirname = dirname(__filename);" in out


def test_export_style():
    assert export_style("module.exports = { a, b };") == "named"
    assert export_style("module.exports = function () {};") == "default"
    assert export_style("export default 1;") == "default"
    assert export_style("exports.a = 1;") == "named"


def test_search_replace_parsing_and_fuzzy_apply():
    response = """Here you go:

pkg/mod.py
<<<<<<< SEARCH
def div(a, b):
    return a / b
=======
def div(a, b):
    return a // b
>>>>>>> REPLACE
"""
    blocks = parse_search_replace(response)
    assert len(blocks) == 1 and blocks[0].path == "pkg/mod.py"
    content = "def div(a, b):   \n    return a / b\n"  # trailing whitespace differs -> fuzzy match
    assert apply_search_replace(content, blocks[0]) == "def div(a, b):\n    return a // b\n"


def test_search_replace_ambiguous_raises():
    try:
        apply_search_replace("x = 1\nx = 1\n", SearchReplace("f.py", "x = 1", "x = 2"))
    except EditApplyError:
        return
    raise AssertionError("expected EditApplyError")
