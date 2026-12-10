"""Connection and migrations. Applied versions live in schema_migrations (and the highest in
PRAGMA user_version)."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"
_NAME = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")


def connect(path: Path | str) -> sqlite3.Connection:
    """Open the database with WAL, foreign keys on, and dict-like rows."""
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def migrate(conn: sqlite3.Connection, migrations_dir: Path = MIGRATIONS_DIR) -> int:
    """Apply every migration not applied yet, in number order, each in its own transaction.

    Applied versions are recorded one by one in `schema_migrations`, so a lower-numbered
    migration that lands after a higher one (parallel changes merged out of order) still runs.
    A database from before that table counts every version up to its PRAGMA user_version as
    applied. user_version is kept at the highest applied version. Returns that version.
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations"
        " (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    applied = {int(r[0]) for r in conn.execute("SELECT version FROM schema_migrations")}
    if not applied:
        legacy = int(conn.execute("PRAGMA user_version").fetchone()[0])
        applied = set(range(1, legacy + 1))
        conn.executemany(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, 'before tracking')",
            [(v,) for v in sorted(applied)],
        )
    files = sorted(p for p in migrations_dir.iterdir() if _NAME.match(p.name))
    for path in files:
        match = _NAME.match(path.name)
        assert match is not None
        version = int(match.group(1))
        if version in applied:
            continue
        script = path.read_text(encoding="utf-8")
        top = max(applied | {version})
        try:
            conn.executescript(
                f"BEGIN;\n{script}\n"
                "INSERT INTO schema_migrations (version, applied_at)"
                f" VALUES ({version}, strftime('%Y-%m-%dT%H:%M:%SZ', 'now'));\n"
                f"PRAGMA user_version = {top};\nCOMMIT;"
            )
        except sqlite3.Error:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        applied.add(version)
    return max(applied, default=0)
