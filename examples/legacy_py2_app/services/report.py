"""Builds text reports from raw documents."""
import sys

from textutils.strings import top_words, word_counts
from textutils.numbers import average, percent


def build_report(documents):
    lengths = [len(word_counts(doc)) for doc in documents]
    report = {
        "documents": len(documents),
        "avg_unique_words": average(lengths),
        "top": top_words(" ".join(documents)),
    }
    return report


def coverage(report, total_words):
    return percent(report["avg_unique_words"], total_words)


def print_report(report, out=sys.stdout):
    print >>out, "Documents:", report["documents"]
    print >>out, "Average unique words:", report["avg_unique_words"]
    for word, count in report["top"]:
        print >>out, "  %-10s %d" % (word, count)
