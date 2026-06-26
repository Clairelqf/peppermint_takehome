"""SQLite connection + schema bootstrap. The store is rebuilt from the extraction cache on every
reconcile, so it is fully reproducible and disposable."""
import sqlite3
from pathlib import Path

SCHEMA = Path(__file__).resolve().parent / "schema.sql"


def connect(path=":memory:"):
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn):
    conn.executescript(SCHEMA.read_text())
    conn.commit()
    return conn
