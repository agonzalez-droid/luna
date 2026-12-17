import argparse
import sys

from .suite import SUITES, render, run


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Luna offline evals")
    ap.add_argument("--suite", action="append", choices=sorted(SUITES), help="run only this suite (repeatable)")
    ap.add_argument("--gate", action="store_true", help="exit 1 on any regression against the previous record, or any failure on a first run")
    ap.add_argument("--no-write", action="store_true", help="do not write a record")
    a = ap.parse_args(argv)
    rec = run(a.suite, write=not a.no_write)
    print(render(rec))
    if a.gate:
        d = rec.get("delta") or {}
        bad = d.get("regressions") or ([] if d.get("previous") else [1 for s in rec["suites"].values() if s["failures"]])
        return 1 if bad else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
