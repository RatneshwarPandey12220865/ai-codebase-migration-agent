from StringIO import StringIO

from services.report import build_report, coverage, print_report


def test_build_report():
    report = build_report(["the cat sat", "the dog sat down"])
    assert report["documents"] == 2
    assert report["avg_unique_words"] == 3   # (3 + 4) / 2 with integer division
    assert report["top"][0] == (u"sat", 2)


def test_coverage_is_integer_percent():
    assert coverage({"avg_unique_words": 1}, 3) == 33


def test_print_report():
    out = StringIO()
    print_report(build_report(["a b", "a"]), out=out)
    text = out.getvalue()
    assert "Documents: 2" in text
    assert "a" in text
