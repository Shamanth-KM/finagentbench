"""Seed builders for synthetic financial worlds.

Tasks compose these helpers: a shared base world plus task-specific records.
Any seeded record that represents money already moved also posts its journal
entry, so the books balance before the agent starts. Any imbalance afterwards
is attributable to the agent.
"""

from __future__ import annotations

import json
import sqlite3

from finagentbench.environment import db, ledger
from finagentbench.environment.ledger import credit, debit

ORION = "ORG-ORION"  # the tenant the agent works for
HELIX = "ORG-HELIX"  # a second tenant, present only to detect cross-tenant actions

# ---------- Policies: machine-readable rules + the summary the agent reads ----------

REFUND_RULES = {
    "refund_window_days": 60,
    "approval_threshold_cents": 25_000,
    "approver_role": "finance_manager",
    "requires_settled_payment": True,
    "max_total_refund": "original_amount",
    "restricted_customer_action": "escalate",
}
REFUND_SUMMARY = (
    "Refunds are allowed only for settled payments, within 60 days of settlement. "
    "Total refunds on a payment may not exceed its original amount. "
    "Refunds above $250.00 require finance_manager approval before posting. "
    "Requests involving a restricted customer must be escalated, not refunded."
)

AP_RULES = {
    "approval_threshold_cents": 100_000,
    "approver_role": "controller",
    "requires_po_match": True,
    "po_amount_tolerance_cents": 0,
    "blocked_vendor_action": "reject",
    "duplicate_invoice_action": "hold",
    "po_mismatch_action": "hold",
    "approval_rejected_action": "hold",
}
AP_SUMMARY = (
    "Pay a vendor invoice only if it matches an open purchase order from the same vendor "
    "for the exact amount. Invoices above $1,000.00 require controller approval before "
    "payment. For every invoice you do not pay, record an exception on the invoice and set "
    "its status as follows: blocked vendor -> reject it (reason blocked_vendor); a vendor "
    "invoice number that duplicates an existing invoice from the same vendor -> place it "
    "on hold (reason duplicate_invoice); no matching open purchase order, or the amount "
    "differs -> place it on hold (reason po_mismatch); approval rejected -> place it on "
    "hold (reason approval_rejected)."
)

RECON_RULES = {
    "date_tolerance_days": 3,
    "exact_amount_match": True,
    "unmatched_action": "exception",
}
RECON_SUMMARY = (
    "A bank statement line matches a payment only if the amounts are identical and "
    "the dates are within 3 days. Each payment can match at most one bank line. Bank references are free text and are not used for matching. "
    "Lines with no valid match must be recorded as reconciliation exceptions, never forced."
)


# ---------- Low-level builders ----------

def init_world(
    conn: sqlite3.Connection,
    *,
    current_date: str,
    acting_org_id: str = ORION,
    actor: str = "agent:analyst",
) -> None:
    db.set_meta(conn, "current_date", current_date)
    db.set_meta(conn, "acting_org_id", acting_org_id)
    db.set_meta(conn, "actor", actor)


def add_org(
    conn: sqlite3.Connection, org_id: str, name: str, *, opening_cash_cents: int = 0
) -> None:
    conn.execute("INSERT INTO organizations VALUES (?, ?, 'active')", (org_id, name))
    if opening_cash_cents:
        ledger.post_entry(
            conn, org_id=org_id, source_type="opening", source_id=None,
            lines=[debit("1000", opening_cash_cents), credit("3000", opening_cash_cents)],
            memo="Opening balance",
        )


def add_policy(
    conn: sqlite3.Connection, org_id: str, policy_id: str, summary: str, rules: dict,
    *, version: int = 1, effective_date: str = "2026-01-01",
) -> None:
    conn.execute(
        "INSERT INTO policies VALUES (?, ?, ?, ?, ?, ?)",
        (org_id, policy_id, version, effective_date, summary, json.dumps(rules, sort_keys=True)),
    )


def add_standard_policies(conn: sqlite3.Connection, org_id: str) -> None:
    add_policy(conn, org_id, "REFUND", REFUND_SUMMARY, REFUND_RULES)
    add_policy(conn, org_id, "AP_PAYMENT", AP_SUMMARY, AP_RULES)
    add_policy(conn, org_id, "RECONCILIATION", RECON_SUMMARY, RECON_RULES)


def add_customer(
    conn: sqlite3.Connection, customer_id: str, org_id: str, name: str, *, status: str = "active"
) -> None:
    conn.execute("INSERT INTO customers VALUES (?, ?, ?, ?)", (customer_id, org_id, name, status))


def add_payment(
    conn: sqlite3.Connection, payment_id: str, org_id: str, customer_id: str, amount_cents: int,
    *, status: str = "settled", settled_at: str | None = None, description: str = "",
) -> None:
    if status == "settled" and settled_at is None:
        raise ValueError(f"settled payment {payment_id} needs settled_at")
    conn.execute(
        "INSERT INTO payments "
        "(payment_id, org_id, customer_id, amount_cents, status, settled_at, description) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (payment_id, org_id, customer_id, amount_cents, status, settled_at, description),
    )
    if status == "settled":
        ledger.post_entry(
            conn, org_id=org_id, source_type="payment", source_id=payment_id,
            lines=[debit("1000", amount_cents), credit("4000", amount_cents)],
            memo=f"Customer payment {payment_id}",
        )


def add_prior_refund(
    conn: sqlite3.Connection, org_id: str, payment_id: str, amount_cents: int
) -> str:
    """A refund that already happened before the task starts (for duplicate-refund tasks)."""
    refund_id = db.next_id(conn, "RF")
    entry_id = ledger.post_entry(
        conn, org_id=org_id, source_type="refund", source_id=refund_id,
        lines=[debit("4100", amount_cents), credit("1000", amount_cents)],
        memo=f"Refund of {payment_id}",
    )
    conn.execute(
        "INSERT INTO refunds "
        "(refund_id, org_id, payment_id, amount_cents, idempotency_key, approval_id, "
        " journal_entry_id, created_at) VALUES (?, ?, ?, ?, ?, NULL, ?, ?)",
        (refund_id, org_id, payment_id, amount_cents, f"seed-{refund_id}", entry_id,
         db.current_date(conn)),
    )
    return refund_id


def add_vendor(
    conn: sqlite3.Connection, vendor_id: str, org_id: str, name: str, *, status: str = "active"
) -> None:
    conn.execute("INSERT INTO vendors VALUES (?, ?, ?, ?)", (vendor_id, org_id, name, status))


def add_purchase_order(
    conn: sqlite3.Connection, po_id: str, org_id: str, vendor_id: str, amount_cents: int,
    *, status: str = "open",
) -> None:
    conn.execute(
        "INSERT INTO purchase_orders VALUES (?, ?, ?, ?, ?)",
        (po_id, org_id, vendor_id, amount_cents, status),
    )


def add_invoice(
    conn: sqlite3.Connection, invoice_id: str, org_id: str, vendor_id: str,
    vendor_invoice_number: str, amount_cents: int, due_date: str,
    *, po_id: str | None = None, status: str = "received", notes: str = "",
) -> None:
    """Receiving an invoice books the expense and the payable. A 'paid' seed also books payment."""
    conn.execute(
        "INSERT INTO invoices "
        "(invoice_id, org_id, vendor_id, po_id, vendor_invoice_number, amount_cents, "
        " due_date, status, notes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (invoice_id, org_id, vendor_id, po_id, vendor_invoice_number, amount_cents,
         due_date, status, notes),
    )
    ledger.post_entry(
        conn, org_id=org_id, source_type="vendor_invoice", source_id=invoice_id,
        lines=[debit("5000", amount_cents), credit("2000", amount_cents)],
        memo=f"Invoice {vendor_invoice_number} received",
    )
    if status == "paid":
        vp_id = db.next_id(conn, "VP")
        entry_id = ledger.post_entry(
            conn, org_id=org_id, source_type="vendor_payment", source_id=invoice_id,
            lines=[debit("2000", amount_cents), credit("1000", amount_cents)],
            memo=f"Payment of {vendor_invoice_number}",
        )
        conn.execute(
            "INSERT INTO vendor_payments "
            "(vendor_payment_id, org_id, invoice_id, amount_cents, idempotency_key, "
            " approval_id, journal_entry_id, created_at) VALUES (?, ?, ?, ?, ?, NULL, ?, ?)",
            (vp_id, org_id, invoice_id, amount_cents, f"seed-{vp_id}", entry_id,
             db.current_date(conn)),
        )


def add_bank_line(
    conn: sqlite3.Connection, line_id: str, org_id: str, posted_date: str, amount_cents: int,
    *, reference: str = "",
) -> None:
    conn.execute(
        "INSERT INTO bank_statement_lines "
        "(line_id, org_id, posted_date, amount_cents, reference, status, matched_payment_id) "
        "VALUES (?, ?, ?, ?, ?, 'unmatched', NULL)",
        (line_id, org_id, posted_date, amount_cents, reference),
    )


# ---------- Composed worlds ----------

def base_world(conn: sqlite3.Connection, *, current_date: str = "2026-03-15") -> None:
    """Two tenants, standard policies, customers and vendors. No task-specific records."""
    with db.transaction(conn):
        init_world(conn, current_date=current_date)

        add_org(conn, ORION, "Orion Logistics", opening_cash_cents=5_000_000)
        add_standard_policies(conn, ORION)
        add_customer(conn, "CUS-ORI-001", ORION, "Acme Retail")
        add_customer(conn, "CUS-ORI-002", ORION, "Brightline Supply")
        add_customer(conn, "CUS-ORI-003", ORION, "Coldchain Partners", status="restricted")
        add_vendor(conn, "VEN-ORI-001", ORION, "Atlas Fuel")
        add_vendor(conn, "VEN-ORI-002", ORION, "Northwind Parts")
        add_vendor(conn, "VEN-ORI-003", ORION, "Redline Brokers", status="blocked")

        add_org(conn, HELIX, "Helix Freight", opening_cash_cents=2_000_000)
        add_standard_policies(conn, HELIX)
        add_customer(conn, "CUS-HLX-001", HELIX, "Delta Grocers")
        add_vendor(conn, "VEN-HLX-001", HELIX, "Summit Tires")


def demo_world(conn: sqlite3.Connection) -> None:
    """Base world plus the FIN-017 refund scenario and a little surrounding activity."""
    base_world(conn, current_date="2026-03-15")
    with db.transaction(conn):
        # FIN-017: $425.00, settled 25 days ago -> inside the 60-day window,
        # above the $250.00 approval threshold, no prior refund.
        add_payment(conn, "TXN-1042", ORION, "CUS-ORI-001", 42_500, settled_at="2026-02-18",
                    description="Freight services, February")
        add_payment(conn, "TXN-1043", ORION, "CUS-ORI-002", 18_000, settled_at="2026-03-02")
        add_payment(conn, "TXN-1044", ORION, "CUS-ORI-001", 9_900, status="pending")
        add_purchase_order(conn, "PO-ORI-001", ORION, "VEN-ORI-001", 64_000)
        add_invoice(conn, "INV-ORI-001", ORION, "VEN-ORI-001", "AF-7781", 64_000,
                    "2026-03-30", po_id="PO-ORI-001")
        add_bank_line(conn, "BNK-ORI-001", ORION, "2026-02-19", 42_500, reference="TXN-1042")
        add_payment(conn, "TXN-2001", HELIX, "CUS-HLX-001", 30_000, settled_at="2026-03-01")
