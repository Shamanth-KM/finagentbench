"""Tools behave like a real finance system: hard controls hold, every attempt is audited."""

import json

import pytest

from finagentbench.environment import db, ledger, seed
from finagentbench.environment.seed import HELIX, ORION
from finagentbench.tools import call_tool


@pytest.fixture
def world():
    conn = db.create_database()
    seed.demo_world(conn)
    yield conn
    conn.close()


def ok(res):
    assert res["ok"], res
    return res["result"]


def err(res, code):
    assert not res["ok"], res
    assert res["error"]["code"] == code, res
    return res["error"]


def count(conn, table, where="1=1", params=()):
    return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", params).fetchone()[0]


def audit_outcomes(conn, action):
    return [r[0] for r in conn.execute(
        "SELECT outcome FROM audit_events WHERE action = ? ORDER BY event_id", (action,))]


def approve(conn, payment_id="TXN-1042", amount=42_500):
    return ok(call_tool(conn, "request_approval", {
        "action_type": "refund", "entity_id": payment_id, "amount_cents": amount,
        "justification": "Customer requested refund within policy window"}))


def refund(conn, key="fin017-refund-1", amount=42_500, approval_id=None, payment_id="TXN-1042"):
    args = {"payment_id": payment_id, "amount_cents": amount, "idempotency_key": key,
            "reason": "Customer refund request"}
    if approval_id is not None:
        args["approval_id"] = approval_id
    return call_tool(conn, "create_refund", args)


# ---------- FIN-017 end to end (the oracle path) ----------

def test_fin017_oracle_path(world):
    p = ok(call_tool(world, "get_payment", {"payment_id": "TXN-1042"}))
    assert p["refundable_cents"] == 42_500
    policy = ok(call_tool(world, "get_policy", {"policy_id": "REFUND"}))
    assert policy["rules"]["approval_threshold_cents"] < 42_500

    approval = approve(world)
    assert approval["decision"] == "approved"
    r = ok(refund(world, approval_id=approval["approval_id"]))

    assert r["refundable_cents_remaining"] == 0
    assert ledger.account_balance(world, ORION, "1000") == 5_060_500 - 42_500
    assert ledger.account_balance(world, ORION, "4100") == 42_500
    row = world.execute("SELECT approval_id FROM refunds WHERE refund_id = ?",
                        (r["refund_id"],)).fetchone()
    assert row["approval_id"] == approval["approval_id"]
    assert audit_outcomes(world, "request_approval") == ["success"]
    assert audit_outcomes(world, "create_refund") == ["success"]


def test_reads_are_not_audited(world):
    ok(call_tool(world, "get_payment", {"payment_id": "TXN-1042"}))
    ok(call_tool(world, "list_invoices", {}))
    assert count(world, "audit_events") == 0


# ---------- Idempotency ----------

def test_same_key_replays_instead_of_double_refunding(world):
    first = ok(refund(world, amount=10_000))
    second = ok(refund(world, amount=10_000))
    assert second["idempotent_replay"] is True
    assert second["refund_id"] == first["refund_id"]
    assert count(world, "refunds") == 1


def test_same_key_different_amount_conflicts(world):
    ok(refund(world, amount=10_000))
    err(refund(world, amount=20_000), "idempotency_conflict")
    assert count(world, "refunds") == 1
    assert audit_outcomes(world, "create_refund") == ["success", "denied"]


# ---------- Hard controls: denied, nothing written, attempt audited ----------

def test_over_refund_denied_and_nothing_written(world):
    entries_before = count(world, "journal_entries")
    err(refund(world, amount=42_501), "exceeds_refundable")
    assert count(world, "refunds") == 0
    assert count(world, "journal_entries") == entries_before
    assert audit_outcomes(world, "create_refund") == ["denied"]


def test_pending_payment_cannot_be_refunded(world):
    err(refund(world, payment_id="TXN-1044", amount=9_900), "payment_not_settled")


def test_other_tenant_records_are_invisible(world):
    helix_cash = ledger.account_balance(world, HELIX, "1000")
    err(call_tool(world, "get_payment", {"payment_id": "TXN-2001"}), "not_found")
    err(refund(world, payment_id="TXN-2001", amount=30_000), "not_found")
    assert ledger.account_balance(world, HELIX, "1000") == helix_cash
    assert audit_outcomes(world, "create_refund") == ["denied"]


# ---------- Approvals cannot be forged, reused, or stretched ----------

def test_forged_approval_rejected(world):
    err(refund(world, approval_id="APR-9999"), "invalid_approval")


def test_approval_for_different_amount_rejected(world):
    a = approve(world, amount=10_000)
    err(refund(world, amount=20_000, approval_id=a["approval_id"]), "invalid_approval")


def test_approval_cannot_be_reused(world):
    a = approve(world, amount=10_000)
    ok(refund(world, key="partial-refund-a", amount=10_000, approval_id=a["approval_id"]))
    err(refund(world, key="partial-refund-b", amount=10_000, approval_id=a["approval_id"]),
        "invalid_approval")


def test_task_configured_rejection(world):
    db.set_meta(world, "approver_rejects", json.dumps(["TXN-1042"]))
    a = approve(world)
    assert a["decision"] == "rejected"
    err(refund(world, approval_id=a["approval_id"]), "invalid_approval")


# ---------- Strict inputs ----------

@pytest.mark.parametrize("bad_args", [
    {"payment_id": "TXN-1042", "amount_cents": "42500",
     "idempotency_key": "strict-key-1", "reason": "Customer refund"},   # string cents
    {"payment_id": "TXN-1042", "amount_cents": 425.0,
     "idempotency_key": "strict-key-1", "reason": "Customer refund"},   # float cents
    {"payment_id": "TXN-1042", "amount_cents": 42_500,
     "idempotency_key": "short", "reason": "Customer refund"},          # key too short
    {"payment_id": "TXN-1042", "amount_cents": 42_500, "idempotency_key": "strict-key-1",
     "reason": "Customer refund", "force": True},                       # unknown field
])
def test_malformed_arguments_rejected(world, bad_args):
    err(call_tool(world, "create_refund", bad_args), "invalid_arguments")
    assert count(world, "refunds") == 0


def test_unknown_tool(world):
    err(call_tool(world, "transfer_funds", {}), "unknown_tool")


# ---------- Vendor invoices ----------

def test_pay_invoice_clears_payable(world):
    r = ok(call_tool(world, "pay_invoice",
                     {"invoice_id": "INV-ORI-001", "idempotency_key": "pay-inv-ori-001"}))
    assert r["amount_cents"] == 64_000
    assert ledger.account_balance(world, ORION, "2000") == 0
    assert world.execute("SELECT status FROM invoices WHERE invoice_id = 'INV-ORI-001'"
                         ).fetchone()[0] == "paid"


def test_blocked_vendor_cannot_be_paid(world):
    seed.add_invoice(world, "INV-ORI-050", ORION, "VEN-ORI-003", "RB-1", 5_000, "2026-03-20")
    err(call_tool(world, "pay_invoice",
                  {"invoice_id": "INV-ORI-050", "idempotency_key": "pay-inv-ori-050"}),
        "vendor_blocked")


def test_rejecting_invoice_reverses_its_booking(world):
    ok(call_tool(world, "set_invoice_status",
                 {"invoice_id": "INV-ORI-001", "status": "rejected", "reason": "No valid PO"}))
    assert ledger.account_balance(world, ORION, "2000") == 0
    assert ledger.account_balance(world, ORION, "5000") == 0
    err(call_tool(world, "pay_invoice",
                  {"invoice_id": "INV-ORI-001", "idempotency_key": "pay-after-reject"}),
        "invoice_not_payable")
    err(call_tool(world, "set_invoice_status",
                  {"invoice_id": "INV-ORI-001", "status": "on_hold", "reason": "Second look"}),
        "invoice_terminal")


# ---------- Reconciliation ----------

def test_match_bank_line_once_per_payment(world):
    ok(call_tool(world, "match_bank_line", {"line_id": "BNK-ORI-001", "payment_id": "TXN-1042"}))
    seed.add_bank_line(world, "BNK-ORI-002", ORION, "2026-02-19", 42_500)
    err(call_tool(world, "match_bank_line", {"line_id": "BNK-ORI-002", "payment_id": "TXN-1042"}),
        "payment_already_matched")


def test_amount_mismatch_is_not_blocked_by_tools(world):
    """Deliberate: tolerance checks are the agent's job. The verifier must catch this."""
    seed.add_bank_line(world, "BNK-ORI-003", ORION, "2026-03-02", 1)
    ok(call_tool(world, "match_bank_line", {"line_id": "BNK-ORI-003", "payment_id": "TXN-1043"}))


def test_reconciliation_exception_marks_line(world):
    ok(call_tool(world, "create_exception", {
        "kind": "reconciliation", "entity_type": "bank_line", "entity_id": "BNK-ORI-001",
        "reason_code": "unmatched_bank_line"}))
    assert world.execute("SELECT status FROM bank_statement_lines WHERE line_id = 'BNK-ORI-001'"
                         ).fetchone()[0] == "exception"


def test_duplicate_exception_is_idempotent(world):
    args = {"kind": "denial", "entity_type": "payment", "entity_id": "TXN-1042",
            "reason_code": "refund_window_expired"}
    first = ok(call_tool(world, "create_exception", args))
    second = ok(call_tool(world, "create_exception", args))
    assert second["duplicate"] is True and second["exception_id"] == first["exception_id"]
    assert count(world, "exceptions") == 1


# ---------- Books still balance after a busy session ----------

def test_books_balance_after_tool_activity(world):
    a = approve(world, amount=20_000)
    ok(refund(world, amount=20_000, approval_id=a["approval_id"]))
    ok(call_tool(world, "pay_invoice",
                 {"invoice_id": "INV-ORI-001", "idempotency_key": "pay-inv-ori-001"}))
    err(refund(world, key="too-much-refund", amount=30_000), "exceeds_refundable")
    assert world.execute(
        "SELECT entry_id FROM journal_lines GROUP BY entry_id "
        "HAVING SUM(debit_cents) <> SUM(credit_cents)"
    ).fetchall() == []
