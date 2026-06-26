"""CLI entry point. `python -m service.cli --reconcile` rebuilds the store and writes out/<study>/."""
import argparse
import json
import sys

from . import pipeline
from .config import STUDIES


def main(argv=None):
    ap = argparse.ArgumentParser(description="Reconciliation service")
    ap.add_argument("--reconcile", action="store_true", help="run the pipeline and write out/<study>/ files")
    ap.add_argument("--out", default=None, help="output directory (default: OUT_DIR or ./out)")
    ap.add_argument("--db", default=":memory:", help="sqlite path to persist the store (default: in-memory)")
    args = ap.parse_args(argv)

    conn, slugs = pipeline.run(out_dir=args.out, db_path=args.db)
    summary = {"status": "done", "studies": slugs}
    for s in STUDIES:
        d = conn.execute("SELECT total_billed,total_collected,outstanding_ar,exceptions_count "
                         "FROM dashboard WHERE study_id=?", (s["study_id"],)).fetchone()
        summary[s["slug"]] = dict(d) if d else None
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
