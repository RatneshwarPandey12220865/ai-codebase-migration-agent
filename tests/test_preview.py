from typer.testing import CliRunner

from migration_agent.cli import app
from migration_agent.fs import read_source
from migration_agent.ingestion.graph import RepoIndex
from migration_agent.preview import preview_codemods, residual_hints, to_mermaid, to_patch
from migration_agent.transforms.recipes import CJS2ESM, PY2TO3


def _snapshot(root):
    return {p.relative_to(root).as_posix(): read_source(p) for p in root.rglob("*") if p.is_file()}


def test_py2_preview_rewrites_syntax_without_touching_disk(py2_repo):
    before = _snapshot(py2_repo)
    previews = preview_codemods(RepoIndex.build(py2_repo, "python"), PY2TO3)

    assert _snapshot(py2_repo) == before  # dry run: nothing written
    by_path = {p.path: p for p in previews}
    assert any(p.changed for p in previews)
    assert all(p.error is None for p in previews)  # codemod output is valid Python 3
    assert "print " not in by_path["app.py"].migrated.replace("print(", "")
    # layers are reported leaves-first
    assert by_path["textutils/numbers.py"].layer < by_path["services/report.py"].layer < by_path["app.py"].layer


def test_preview_flags_the_integer_division_codemods_cannot_fix(py2_repo):
    previews = preview_codemods(RepoIndex.build(py2_repo, "python"), PY2TO3)
    flagged = [p for p in previews if any("integer division" in n for n in p.notes)]
    assert flagged, "the sample's sum(values) / len(values) should be left for the LLM"


def test_preview_can_be_limited_to_some_files(py2_repo):
    previews = preview_codemods(RepoIndex.build(py2_repo, "python"), PY2TO3, files=["app.py"])
    assert [p.path for p in previews] == ["app.py"]


def test_cjs_preview_produces_esm(cjs_repo):
    previews = preview_codemods(RepoIndex.build(cjs_repo, "javascript"), CJS2ESM)
    migrated = "".join(p.migrated for p in previews)
    assert "import " in migrated and "export " in migrated
    patch = to_patch(previews)
    assert patch.startswith("--- a/") and "+++ b/" in patch


def test_residual_hints_report_line_numbers():
    source = "import urllib2\nx = d.keys()[0]\n"
    assert residual_hints(source, "python") == [
        "line 2: dict view is indexed; wrap in list()",
        "line 1: urllib2/urlparse moved to urllib.request/urllib.parse",
    ]


def test_residual_hints_ignore_comments():
    assert residual_hints("x = 1  # (3 + 4) / 2 with integer division\n", "python") == []


def test_mermaid_export_groups_files_by_layer(py2_repo):
    diagram = to_mermaid(RepoIndex.build(py2_repo, "python"))
    assert diagram.startswith("flowchart BT\n")
    assert 'subgraph L1["Layer 1"]' in diagram
    assert '"services/report.py"' in diagram and "-->" in diagram


def test_cli_preview_writes_a_patch(py2_repo, tmp_path):
    out = tmp_path / "py3.patch"
    result = CliRunner().invoke(app, ["preview", str(py2_repo), "--no-diff", "--patch", str(out)])
    assert result.exit_code == 0, result.output
    assert "Nothing was written" in result.output
    assert out.read_text(encoding="utf-8").startswith("--- a/")
