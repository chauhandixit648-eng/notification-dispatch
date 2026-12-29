import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"


def db_path():
    return os.environ.get("DATABASE_PATH", "dispatch.db")


def now_ms():
    return int(time.time() * 1000)


def connect(path=None):
    conn = sqlite3.connect(path or db_path(), timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")  # readers don't block the writer
    return conn


@contextmanager
def transaction(conn):
    """BEGIN IMMEDIATE takes the write lock up front, so two workers can't claim one job."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def migrate(path=None):
    """Apply pending .sql files in filename order, each one atomically."""
    conn = connect(path)
    applied = []
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, applied_at INTEGER)")
        done = {r["version"] for r in conn.execute("SELECT version FROM schema_migrations")}
        for file in sorted(MIGRATIONS.glob("*.sql")):
            if file.stem in done:
                continue
            try:
                conn.executescript(
                    f"BEGIN IMMEDIATE;\n{file.read_text(encoding='utf-8')}\n"
                    f"INSERT INTO schema_migrations VALUES ('{file.stem}', {now_ms()});\nCOMMIT;"
                )
            except sqlite3.Error:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            applied.append(file.stem)
    finally:
        conn.close()
    return applied
