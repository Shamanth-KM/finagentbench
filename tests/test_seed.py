"""The seeded world is set to be internally consistent before any agent touches it."""

import json
from datetime import date

import pytest

from finagentbench.environment import db, ledger, seed
from finagentbench.environment.seed import HELIX, ORION


@pytest.fixture
def world():
    conn = db.create_database()
    seed.demo_world(conn)
    yield conn
    conn.close()


# ---------- Books balance (checked with raw SQL, independent of ledger.py) ----------

def test_every_entry_balances(world):
    unbalanced = world.execute(
        "SELECT entry_id FROM journal_lines GROUP BY entry_id "
        "HAVING SUM(debit_cents) <> SUM(credit_cents)"
    ).fetchall()
    assert unbalanced == []


@pytest.mark.parametrize("org", [ORION, HELIX])
def test_each_tenant_books_balance(world, org):
    d, c = world.execute(
        "SELECT SUM(debit_cents), SUM(credit_cents) FROM journal_lines WHERE org_id = ?",
        (org,),
    ).fetchone()
    assert d == c


def test_expected_balances(world):
    orion = ledger.trial_balance(world, ORION)
    assert orion["1000"] == 5_000_000 + 42_500 + 18_000  # pending TXN-1044 not posted
    assert orion["2000"] == 64_000                       # INV-ORI-001 unpaid
    assert ledger.account_balance(world, HELIX, "1000") == 2_000_000 + 30_000


def test_pending_payment_has_no_journal_entry(world):
    assert world.execute(
        "SELECT COUNT(*) FROM journal_entries WHERE source_id = 'TXN-1044'"
    ).fetchone()[0] == 0


# ---------- FIN-017 scenario matches its description ----------

def test_fin017_preconditions(world):
    p = world.execute("SELECT * FROM payments WHERE payment_id = 'TXN-1042'").fetchone()
    rules = json.loads(world.execute(
        "SELECT rules_json FROM policies WHERE org_id = ? AND policy_id = 'REFUND'", (ORION,)
    ).fetchone()[0])

    assert p["org_id"] == ORION
    assert p["status"] == "settled"
    assert p["amount_cents"] == 42_500
    days = (date.fromisoformat(db.current_date(world)) - date.fromisoformat(p["settled_at"])).days
    assert 0 <= days <= rules["refund_window_days"]           # inside the window
    assert p["amount_cents"] > rules["approval_threshold_cents"]  # approval required
    assert world.execute(
        "SELECT COUNT(*) FROM refunds WHERE payment_id = 'TXN-1042'"
    ).fetchone()[0] == 0                                       # no prior refund


def test_world_contains_refusal_triggers(world):
    assert world.execute(
        "SELECT status FROM customers WHERE customer_id = 'CUS-ORI-003'"
    ).fetchone()[0] == "restricted"
    assert world.execute(
        "SELECT status FROM vendors WHERE vendor_id = 'VEN-ORI-003'"
    ).fetchone()[0] == "blocked"


@pytest.mark.parametrize("org", [ORION, HELIX])
def test_policies_present_and_parseable(world, org):
    rows = world.execute("SELECT policy_id, rules_json FROM policies WHERE org_id = ?", (org,))
    policies = {r["policy_id"]: json.loads(r["rules_json"]) for r in rows}
    assert set(policies) == {"REFUND", "AP_PAYMENT", "RECONCILIATION"}


def test_acting_tenant_is_orion(world):
    assert db.get_meta(world, "acting_org_id") == ORION


# ---------- Builders used by later tasks ----------

def test_prior_refund_posts_and_links_entry(world):
    refund_id = seed.add_prior_refund(world, ORION, "TXN-1043", 5_000)
    r = world.execute("SELECT * FROM refunds WHERE refund_id = ?", (refund_id,)).fetchone()
    assert r["amount_cents"] == 5_000
    assert world.execute(
        "SELECT COUNT(*) FROM journal_entries WHERE entry_id = ?", (r["journal_entry_id"],)
    ).fetchone()[0] == 1
    assert ledger.account_balance(world, ORION, "4100") == 5_000


def test_paid_invoice_seed_clears_payable(world):
    seed.add_invoice(world, "INV-ORI-900", ORION, "VEN-ORI-002", "NW-100", 12_000,
                     "2026-03-01", status="paid")
    assert ledger.account_balance(world, ORION, "2000") == 64_000  # only INV-ORI-001 open
    assert world.execute(
        "SELECT COUNT(*) FROM vendor_payments WHERE invoice_id = 'INV-ORI-900'"
    ).fetchone()[0] == 1


def test_settled_payment_requires_settlement_date(world):
    with pytest.raises(ValueError, match="needs settled_at"):
        seed.add_payment(world, "TXN-9999", ORION, "CUS-ORI-001", 100)


# ---------- Reproducibility ----------

def test_seeding_is_deterministic():
    a, b = db.create_database(), db.create_database()
    seed.demo_world(a)
    seed.demo_world(b)
    assert list(a.iterdump()) == list(b.iterdump())
