"""CLI entry point.

  python -m service.cli --reconcile   rebuild the store, write out/<study>/, print a summary
  python -m service.cli --validate    rebuild + run the tie-out / bank-feed invariants (exit 1 on fail)
"""
import argparse
import json
import sys

from . import pipeline, validate
from .config import STUDIES


def main(argv=None):
    ap = argparse.ArgumentParser(description="Reconciliation service")
    ap.add_argument("--reconcile", action="store_true", help="run the pipeline and write out/<study>/ files")
    ap.add_argument("--validate", action="store_true",
                    help="run the post-reconcile invariants (dashboard tie-out + bank-feed audit); exit 1 if they fail")
    ap.add_argument("--out", default=None, help="output directory (default: OUT_DIR or ./out)")
    ap.add_argument("--db", default=":memory:", help="sqlite path to persist the store (default: in-memory)")
    args = ap.parse_args(argv)

    # --validate alone rebuilds in memory and only checks; otherwise we reconcile and write out/.
    if args.validate and not args.reconcile:
        conn = pipeline.build(db_path=args.db)
    else:
        conn, slugs = pipeline.run(out_dir=args.out, db_path=args.db)
        summary = {"status": "done", "studies": slugs}
        for s in STUDIES:
            d = conn.execute("SELECT total_billed,total_collected,outstanding_ar,exceptions_count "
                             "FROM dashboard WHERE study_id=?", (s["study_id"],)).fetchone()
            summary[s["slug"]] = dict(d) if d else None
        print(json.dumps(summary, indent=2))

    report = validate.validate_all(conn)
    if args.validate:
        print(validate.format_report(report))
        return 0 if report["ok"] else 1
    # On a plain --reconcile, surface a one-line tie-out verdict so an imbalance never ships silently.
    print(f"tie-out: {'PASS' if report['ok'] else 'FAIL'} "
          f"({report['summary']['studies_balanced']}/{report['summary']['studies_total']} studies balanced, "
          f"{report['summary']['deposits_unexplained']} unexplained deposit(s))")
    return 0


if __name__ == "__main__":
    sys.exit(main())
