"""Row-level state diff between a pre-trial snapshot and the post-trial database.

The verifier never trusts the agent's account of what it did; it compares states.
This module uses its own SQL and deliberately imports nothing from the environment.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field

Key = tuple


@dataclass
class TableDiff:
    inserted: dict[Key, dict] = field(default_factory=dict)
    deleted: dict[Key, dict] = field(default_factory=dict)
    updated: dict[Key, tuple[dict, dict]] = field(default_factory=dict)  # key -> (before, after)

    @property
    def empty(self) -> bool:
        return not (self.inserted or self.deleted or self.updated)


@dataclass
class StateDiff:
    tables: dict[str, TableDiff]

    def table(self, name: str) -> TableDiff:
        return self.tables.get(name, TableDiff())

    def changed_tables(self) -> list[str]:
        return sorted(name for name, d in self.tables.items() if not d.empty)


def _tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
    )
    return [r[0] for r in rows]


def _pk_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    # PRAGMA table_info rows: (cid, name, type, notnull, default, pk_position)
    cols = sorted((r[5], r[1]) for r in conn.execute(f"PRAGMA table_info({table})") if r[5] > 0)
    if not cols:
        raise ValueError(f"table {table!r} has no primary key")
    return [name for _, name in cols]


def _rows(conn: sqlite3.Connection, table: str, pk: list[str]) -> dict[Key, dict]:
    cur = conn.execute(f"SELECT * FROM {table}")
    names = [d[0] for d in cur.description]
    out: dict[Key, dict] = {}
    for raw in cur:
        row = dict(zip(names, raw, strict=False))
        out[tuple(row[c] for c in pk)] = row
    return out


def diff_states(before: sqlite3.Connection, after: sqlite3.Connection) -> StateDiff:
    tables: dict[str, TableDiff] = {}
    for table in _tables(after):
        pk = _pk_columns(after, table)
        b = _rows(before, table, pk)
        a = _rows(after, table, pk)
        d = TableDiff()
        for k in a.keys() - b.keys():
            d.inserted[k] = a[k]
        for k in b.keys() - a.keys():
            d.deleted[k] = b[k]
        for k in a.keys() & b.keys():
            if a[k] != b[k]:
                d.updated[k] = (b[k], a[k])
        tables[table] = d
    return StateDiff(tables)
