"""Database lifecycle: create, open, clone, and transact on task databases.

Every trial runs against its own copy of a seeded database, so no trial can
contaminate another. The verifier keeps a pre-trial clone to diff against.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from importlib.resources import files
from pathlib import Path

SCHEMA_SQL = files("finagentbench.environment").joinpath("schema.sql").read_text()

MEMORY = ":memory:"


def connect(path: Path | str = MEMORY) -> sqlite3.Connection:
    """Open a connection with foreign keys on and explicit transaction control."""
    # isolation_level=None: no implicit transactions; we issue BEGIN/COMMIT ourselves.
    conn = sqlite3.connect(str(path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _prepare_file(path: Path | str) -> None:
    if str(path) != MEMORY:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.unlink(missing_ok=True)


def create_database(path: Path | str = MEMORY) -> sqlite3.Connection:
    """Create a brand-new database with the schema and chart of accounts."""
    _prepare_file(path)
    conn = connect(path)
    conn.executescript(SCHEMA_SQL)
    return conn


def clone_database(source: sqlite3.Connection, dest: Path | str = MEMORY) -> sqlite3.Connection:
    """Copy an entire database (e.g. a seeded template) into a fresh connection."""
    _prepare_file(dest)
    target = connect(dest)
    source.backup(target)
    return target


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """All-or-nothing block. Nested calls join the outermost transaction."""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


# ---------- Environment metadata: simulated clock, acting tenant, ID counters ----------

def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO env_meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def get_meta(conn: sqlite3.Connection, key: str) -> str:
    row = conn.execute("SELECT value FROM env_meta WHERE key = ?", (key,)).fetchone()
    if row is None:
        raise KeyError(f"env_meta is missing {key!r}")
    return str(row["value"])


def current_date(conn: sqlite3.Connection) -> str:
    """Today's date in the simulation (ISO YYYY-MM-DD). Never wall-clock time."""
    return get_meta(conn, "current_date")


def next_id(conn: sqlite3.Connection, prefix: str) -> str:
    """Deterministic, per-database sequential IDs, e.g. 'JE-0001', 'RF-0001'."""
    key = f"seq:{prefix}"
    row = conn.execute("SELECT value FROM env_meta WHERE key = ?", (key,)).fetchone()
    n = int(row["value"]) + 1 if row else 1
    set_meta(conn, key, str(n))
    return f"{prefix}-{n:04d}"
