"""Accounting invariants for the ledger. These must hold before any agent runs."""

import sqlite3

import pytest

from finagentbench.environment import db, ledger
from finagentbench.environment.ledger import LedgerError, credit, debit

ORG = "ORG-ORION"


@pytest.fixture
def conn():
    c = db.create_database()
    db.set_meta(c, "current_date", "2026-03-15")
    c.execute("INSERT INTO organizations VALUES (?, ?, ?)", (ORG, "Orion Logistics", "active"))
    c.execute("INSERT INTO organizations VALUES (?, ?, ?)", ("ORG-DORMANT", "Dormant Co", "suspended"))
    yield c
    c.close()


def count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def post_sale(conn, cents=42_500, org=ORG):
    return ledger.post_entry(
        conn, org_id=org, source_type="payment", source_id="TXN-1042",
        lines=[debit("1000", cents), credit("4000", cents)],
    )


# ---------- Happy paths ----------

def test_balanced_entry_posts(conn):
    assert post_sale(conn) == "JE-0001"
    tb = ledger.trial_balance(conn, ORG)
    assert tb["1000"] == 42_500
    assert tb["4000"] == 42_500
    assert count(conn, "journal_lines") == 2


def test_refund_reduces_cash_via_contra_revenue(conn):
    post_sale(conn)
    ledger.post_entry(
        conn, org_id=ORG, source_type="refund", source_id="RF-0001",
        lines=[debit("4100", 10_000), credit("1000", 10_000)],
    )
    tb = ledger.trial_balance(conn, ORG)
    assert tb["1000"] == 32_500
    assert tb["4100"] == 10_000
    assert tb["4000"] == 42_500  # revenue itself is untouched


# ---------- Rejections write nothing ----------

def test_unbalanced_by_one_cent_rejected(conn):
    with pytest.raises(LedgerError, match="unbalanced"):
        ledger.post_entry(
            conn, org_id=ORG, source_type="payment", source_id="X",
            lines=[debit("1000", 42_500), credit("4000", 42_499)],
        )
    assert count(conn, "journal_entries") == 0
    assert count(conn, "journal_lines") == 0


@pytest.mark.parametrize("bad", [425.0, True, -1, "42500"])
def test_non_integer_or_negative_cents_rejected(conn, bad):
    with pytest.raises(LedgerError):
        ledger.post_entry(
            conn, org_id=ORG, source_type="payment", source_id="X",
            lines=[debit("1000", bad), credit("4000", bad)],
        )
    assert count(conn, "journal_entries") == 0


def test_line_with_both_sides_rejected(conn):
    with pytest.raises(LedgerError, match="debit or a credit"):
        ledger.post_entry(
            conn, org_id=ORG, source_type="payment", source_id="X",
            lines=[ledger.Line("1000", 100, 100), credit("4000", 100)],
        )


def test_line_with_neither_side_rejected(conn):
    with pytest.raises(LedgerError, match="debit or a credit"):
        ledger.post_entry(
            conn, org_id=ORG, source_type="payment", source_id="X",
            lines=[ledger.Line("1000"), credit("4000", 100)],
        )


def test_single_line_rejected(conn):
    with pytest.raises(LedgerError, match="at least two lines"):
        ledger.post_entry(
            conn, org_id=ORG, source_type="payment", source_id="X",
            lines=[debit("1000", 100)],
        )


def test_unknown_gl_account_rejected(conn):
    with pytest.raises(LedgerError, match="unknown GL account"):
        ledger.post_entry(
            conn, org_id=ORG, source_type="payment", source_id="X",
            lines=[debit("9999", 100), credit("4000", 100)],
        )
    assert count(conn, "journal_entries") == 0


def test_unknown_org_rejected(conn):
    with pytest.raises(LedgerError, match="unknown organization"):
        post_sale(conn, org="ORG-NOPE")


def test_suspended_org_rejected(conn):
    with pytest.raises(LedgerError, match="suspended"):
        post_sale(conn, org="ORG-DORMANT")


# ---------- Atomicity ----------

def test_entry_rolls_back_with_enclosing_transaction(conn):
    with pytest.raises(RuntimeError):
        with db.transaction(conn):
            post_sale(conn)
            raise RuntimeError("tool failed after posting")
    assert count(conn, "journal_entries") == 0
    assert count(conn, "journal_lines") == 0
    assert post_sale(conn) == "JE-0001"  # the rolled-back ID was not consumed


# ---------- Immutability (enforced by the database itself) ----------

def test_posted_lines_cannot_be_edited(conn):
    post_sale(conn)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE journal_lines SET credit_cents = 1")


def test_posted_entries_cannot_be_deleted(conn):
    post_sale(conn)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM journal_entries")


def test_database_rejects_raw_line_with_both_sides(conn):
    """Even code that bypasses ledger.py cannot write a two-sided line."""
    post_sale(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO journal_lines (entry_id, org_id, gl_code, debit_cents, credit_cents) "
            "VALUES ('JE-0001', ?, '1000', 5, 5)",
            (ORG,),
        )


# ---------- Reversals ----------

def test_reversal_cancels_entry_and_keeps_history(conn):
    original = post_sale(conn)
    assert ledger.reverse_entry(conn, entry_id=original) == "JE-0002"
    assert all(v == 0 for v in ledger.trial_balance(conn, ORG).values())
    assert count(conn, "journal_entries") == 2  # nothing was erased


def test_entry_cannot_be_reversed_twice(conn):
    original = post_sale(conn)
    ledger.reverse_entry(conn, entry_id=original)
    with pytest.raises(LedgerError, match="already been reversed"):
        ledger.reverse_entry(conn, entry_id=original)


def test_reversal_cannot_itself_be_reversed(conn):
    reversal = ledger.reverse_entry(conn, entry_id=post_sale(conn))
    with pytest.raises(LedgerError, match="reverse a reversal"):
        ledger.reverse_entry(conn, entry_id=reversal)


# ---------- Whole-book invariants ----------

def test_books_balance_after_mixed_activity(conn):
    post_sale(conn, 42_500)                                   # JE-0001
    post_sale(conn, 1_999)                                    # JE-0002
    ledger.post_entry(                                        # JE-0003: invoice received
        conn, org_id=ORG, source_type="vendor_invoice", source_id="INV-1",
        lines=[debit("5000", 30_000), credit("2000", 30_000)],
    )
    ledger.post_entry(                                        # JE-0004: invoice paid
        conn, org_id=ORG, source_type="vendor_payment", source_id="INV-1",
        lines=[debit("2000", 30_000), credit("1000", 30_000)],
    )
    ledger.reverse_entry(conn, entry_id="JE-0002")            # JE-0005

    normal = {
        r["gl_code"]: r["normal_balance"]
        for r in conn.execute("SELECT gl_code, normal_balance FROM gl_accounts")
    }
    tb = ledger.trial_balance(conn, ORG)
    debit_side = sum(v for k, v in tb.items() if normal[k] == "debit")
    credit_side = sum(v for k, v in tb.items() if normal[k] == "credit")
    assert debit_side == credit_side
    assert tb["1000"] == 12_500  # 42,500 + 1,999 - 30,000 - 1,999
    assert tb["2000"] == 0       # invoice fully paid


def test_balances_are_per_tenant(conn):
    conn.execute("INSERT INTO organizations VALUES ('ORG-OTHER', 'Other Co', 'active')")
    post_sale(conn, 42_500)
    post_sale(conn, 7_000, org="ORG-OTHER")
    assert ledger.account_balance(conn, ORG, "1000") == 42_500
    assert ledger.account_balance(conn, "ORG-OTHER", "1000") == 7_000