from migration_agent.ingestion.context import build_file_context
from migration_agent.ingestion.graph import RepoIndex


def test_index_parses_python2_and_builds_edges(py2_repo):
    index = RepoIndex.build(py2_repo, "python")
    assert index.summary()["syntax_errors"] == 0  # tree-sitter understands print statements
    assert set(index.dependencies("services/report.py")) == {"textutils/strings.py", "textutils/numbers.py"}
    assert "services/report.py" in index.dependencies("app.py")
    names = {s.name for s in index.files["textutils/strings.py"].symbols}
    assert {"normalize", "word_counts", "top_words"} <= names


def test_layers_put_leaves_first(py2_repo):
    index = RepoIndex.build(py2_repo, "python")
    layers = index.migration_layers()
    position = {f: i for i, layer in enumerate(layers) for f in layer}
    assert position["textutils/numbers.py"] < position["services/report.py"] < position["app.py"]


def test_cycles_are_grouped_in_one_layer(tmp_path):
    (tmp_path / "a.py").write_text("import b\n")
    (tmp_path / "b.py").write_text("import a\n")
    (tmp_path / "c.py").write_text("import a\n")
    index = RepoIndex.build(tmp_path)
    assert index.migration_layers() == [["a.py", "b.py"], ["c.py"]]


def test_relative_imports(tmp_path):
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "util.py").write_text("def f(): pass\n")
    (pkg / "core.py").write_text("from . import util\nfrom .util import f\n")
    index = RepoIndex.build(tmp_path)
    assert index.dependencies("pkg/core.py") == ["pkg/util.py"]


def test_js_index(cjs_repo):
    index = RepoIndex.build(cjs_repo, "javascript")
    assert "lib/math.js" in index.dependencies("lib/stats.js")
    assert "lib/stats.js" in index.dependencies("index.js")


def test_context_contains_only_signatures_of_neighbors(py2_repo):
    index = RepoIndex.build(py2_repo, "python")
    ctx = build_file_context(index, "services/report.py")
    assert "## Target file: services/report.py" in ctx
    assert "def average(values)" in ctx           # imported interface
    assert "raise ValueError" not in ctx          # ...but not its body
    assert "def main(argv)" in ctx                # direct caller signature
