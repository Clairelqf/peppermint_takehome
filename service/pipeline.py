"""End-to-end pipeline: build a fresh store from the extraction cache, classify, reconcile, and
(optionally) emit the answer files. Returns the live connection so the API can serve queries."""
import os
from pathlib import Path

from . import db, ingest, classify, reconcile, emit

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = Path(os.environ.get("OUT_DIR", ROOT / "out"))


def build(db_path=":memory:"):
    conn = db.connect(db_path)
    db.init_db(conn)
    ingest.ingest_all(conn)
    classify.classify_all(conn)
    reconcile.reconcile(conn)
    return conn


def run(out_dir=None, db_path=":memory:"):
    conn = build(db_path)
    slugs = emit.emit_all(conn, out_dir or OUT_DIR)
    return conn, slugs
