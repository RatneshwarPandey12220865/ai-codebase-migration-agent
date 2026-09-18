"""CLI entry point."""
import sys

from services.report import build_report, print_report


def main(argv):
    docs = [open(path).read() for path in argv[1:]]
    if not docs:
        print "usage: app.py FILE [FILE ...]"
        return 1
    print_report(build_report(docs))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
