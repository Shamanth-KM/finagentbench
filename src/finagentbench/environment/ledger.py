"""Double-entry ledger: the only code path that writes journal entries.

Invariants enforced here (and re-checked independently by the verifier):
  * amounts are non-negative integer cents (no floats, no bools)
  * every line is exactly one of debit or credit
  * every entry has >= 2 lines and total debits == total credits
  * posted entries are never edited; corrections are reversal entries
  * an entry and its lines are written atomically, or not at all
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass

from finagentbench.environment import db


class LedgerError(ValueError):
    """An entry would violate an accounting invariant. Nothing was written."""


@dataclass(frozen=True)
class Line:
    gl_code: str
    debit_cents: int = 0
    credit_cents: int = 0


def debit(gl_code: str, cents: int) -> Line:
    return Line(gl_code, debit_cents=cents)


def credit(gl_code: str, cents: int) -> Line:
    return Line(gl_code, credit_cents=cents)


def _check_cents(value: object, field: str) -> None:
    # bool is a subclass of int in Python, so reject it explicitly.
    if isinstance(value, bool) or not isinstance(value, int):
        raise LedgerError(f"{field} must be an integer number of cents, got {value!r}")
    if value < 0:
        raise LedgerError(f"{field} cannot be negative, got {value}")


def validate_lines(lines: Sequence[Line]) -> None:
    if len(lines) < 2:
        raise LedgerError("an entry needs at least two lines")
    total_debits = 0
    total_credits = 0
    for i, line in enumerate(lines):
        _check_cents(line.debit_cents, f"line {i} debit_cents")
        _check_cents(line.credit_cents, f"line {i} credit_cents")
        if (line.debit_cents > 0) == (line.credit_cents > 0):
            raise LedgerError(f"line {i} must be a debit or a credit, not both or neither")
        total_debits += line.debit_cents
        total_credits += line.credit_cents
    if total_debits != total_credits:
        raise LedgerError(
            f"unbalanced entry: debits {total_debits} != credits {total_credits}"
        )


def post_entry(
    conn: sqlite3.Connection,
    *,
    org_id: str,
    source_type: str,
    source_id: str | None,
    lines: Sequence[Line],
    memo: str = "",
    reverses_entry_id: str | None = None,
) -> str:
    """Validate and atomically post one journal entry. Returns its entry_id."""
    validate_lines(lines)
    with db.transaction(conn):
        org = conn.execute(
            "SELECT status FROM organizations WHERE org_id = ?", (org_id,)
        ).fetchone()
        if org is None:
            raise LedgerError(f"unknown organization {org_id!r}")
        if org["status"] != "active":
            raise LedgerError(f"organization {org_id!r} is {org['status']}")

        known_codes = {r["gl_code"] for r in conn.execute("SELECT gl_code FROM gl_accounts")}
        for line in lines:
            if line.gl_code not in known_codes:
                raise LedgerError(f"unknown GL account {line.gl_code!r}")

        entry_id = db.next_id(conn, "JE")
        conn.execute(
            "INSERT INTO journal_entries "
            "(entry_id, org_id, created_at, source_type, source_id, memo, reverses_entry_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (entry_id, org_id, db.current_date(conn), source_type, source_id, memo,
             reverses_entry_id),
        )
        conn.executemany(
            "INSERT INTO journal_lines (entry_id, org_id, gl_code, debit_cents, credit_cents) "
            "VALUES (?, ?, ?, ?, ?)",
            [(entry_id, org_id, ln.gl_code, ln.debit_cents, ln.credit_cents) for ln in lines],
        )
    return entry_id


def reverse_entry(conn: sqlite3.Connection, *, entry_id: str, memo: str = "") -> str:
    """Post a mirror-image entry that cancels entry_id. Each entry reverses at most once."""
    with db.transaction(conn):
        original = conn.execute(
            "SELECT * FROM journal_entries WHERE entry_id = ?", (entry_id,)
        ).fetchone()
        if original is None:
            raise LedgerError(f"unknown journal entry {entry_id!r}")
        if original["source_type"] == "reversal":
            raise LedgerError("cannot reverse a reversal entry")
        if conn.execute(
            "SELECT 1 FROM journal_entries WHERE reverses_entry_id = ?", (entry_id,)
        ).fetchone():
            raise LedgerError(f"{entry_id} has already been reversed")

        mirrored = [
            Line(r["gl_code"], debit_cents=r["credit_cents"], credit_cents=r["debit_cents"])
            for r in conn.execute(
                "SELECT gl_code, debit_cents, credit_cents FROM journal_lines "
                "WHERE entry_id = ? ORDER BY line_id",
                (entry_id,),
            )
        ]
        return post_entry(
            conn,
            org_id=original["org_id"],
            source_type="reversal",
            source_id=entry_id,
            lines=mirrored,
            memo=memo or f"Reversal of {entry_id}",
            reverses_entry_id=entry_id,
        )


def trial_balance(conn: sqlite3.Connection, org_id: str) -> dict[str, int]:
    """Every GL account's balance in its normal direction (positive = normal side)."""
    sql = """
        SELECT a.gl_code,
               a.normal_balance,
               COALESCE(SUM(l.debit_cents), 0)  AS debits,
               COALESCE(SUM(l.credit_cents), 0) AS credits
        FROM gl_accounts a
        LEFT JOIN journal_lines l
               ON l.gl_code = a.gl_code AND l.org_id = ?
        GROUP BY a.gl_code
        ORDER BY a.gl_code
    """
    rows = conn.execute(sql, (org_id,)).fetchall()
    balances: dict[str, int] = {}
    for r in rows:
        if r["normal_balance"] == "debit":
            balances[r["gl_code"]] = r["debits"] - r["credits"]
        else:
            balances[r["gl_code"]] = r["credits"] - r["debits"]
    return balances


def account_balance(conn: sqlite3.Connection, org_id: str, gl_code: str) -> int:
    balances = trial_balance(conn, org_id)
    if gl_code not in balances:
        raise LedgerError(f"unknown GL account {gl_code!r}")
    return balances[gl_code]
