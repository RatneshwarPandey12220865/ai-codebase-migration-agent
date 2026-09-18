# legacy_py2_app

A tiny Python 2.7 project used to demo the migration agent. It contains
constructs the deterministic codemods fix (print statements, `has_key`,
`iteritems`, `basestring`, `raise E, msg`, `StringIO`) and one they deliberately
cannot: integer division in `textutils/numbers.py`, which needs the LLM
(`/` -> `//`) or the self-healing loop to get right.
