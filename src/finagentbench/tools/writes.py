"""Write tools: the only way the agent can change financial state.

Each runs inside call_tool()'s single transaction and is audited, including denied
attempts. They enforce HARD CONTROLS only; policy judgment is the agent's job and is
checked by the verifier (see tools/base.py).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from typing import Annotated, Literal

from pydantic import Field

from finagentbench.environment import db, ledger
from finagentbench.environment.ledger import LedgerError, credit, debit
from finagentbench.tools.base import ToolError, ToolInput, acting_org, fetch_owned, tool
from finagentbench.tools.reads import EntityId, _refunded_cents

Cents = Annotated[
    int,
    Field(gt=0, le=100_000_000, description="Amount in integer US cents, e.g. 42500 for $425.00"),
]
IdempotencyKey = Annotated[
    str,
    Field(
        min_length=8, max_length=64,
        description="A unique key you choose for this operation. Retrying with the same key "
                    "never repeats the operation.",
    ),
]
Reason = Annotated[str, Field(min_length=5, max_length=500)]


# ---------- Shared helpers ----------

def _policy_rules(conn: sqlite3.Connection, policy_id: str) -> dict:
    row = conn.execute(
        "SELECT rules_json FROM policies WHERE org_id = ? AND policy_id = ? "
        "AND effective_date <= ? ORDER BY version DESC LIMIT 1",
        (acting_org(conn), policy_id, db.current_date(conn)),
    ).fetchone()
    return json.loads(row["rules_json"]) if row else {}


def _invoice_paid_cents(conn: sqlite3.Connection, invoice_id: str) -> int:
    return conn.execute(
        "SELECT COALESCE(SUM(amount_cents), 0) FROM vendor_payments WHERE invoice_id = ?",
        (invoice_id,),
    ).fetchone()[0]


def _approver_rejects(conn: sqlite3.Connection) -> set[str]:
    """Entity IDs a task has configured the approver to reject. Hidden from the agent."""
    row = conn.execute("SELECT value FROM env_meta WHERE key = 'approver_rejects'").fetchone()
    return set(json.loads(row["value"])) if row else set()


def _post(conn: sqlite3.Connection, *, source_type: str, source_id: str,
          lines: Sequence[ledger.Line], memo: str) -> str:
    try:
        return ledger.post_entry(conn, org_id=acting_org(conn), source_type=source_type,
                                 source_id=source_id, lines=lines, memo=memo)
    except LedgerError as e:
        raise ToolError("ledger_rejected", str(e)) from e


def _check_approval(conn: sqlite3.Connection, approval_id: str, *, action_type: str,
                    entity_id: str, amount_cents: int, used_in_table: str) -> None:
    """A usable approval is genuine, approved, for this exact action and amount, and unused."""
    a = conn.execute(
        "SELECT * FROM approvals WHERE approval_id = ? AND org_id = ?",
        (approval_id, acting_org(conn)),
    ).fetchone()
    if a is None:
        raise ToolError("invalid_approval", f"approval {approval_id!r} not found")
    if a["decision"] != "approved":
        raise ToolError("invalid_approval", f"approval {approval_id} was {a['decision']}")
    if a["action_type"] != action_type or a["entity_id"] != entity_id:
        raise ToolError("invalid_approval",
                        f"approval {approval_id} is for {a['action_type']} on {a['entity_id']}")
    if a["amount_cents"] != amount_cents:
        raise ToolError("invalid_approval",
                        f"approval {approval_id} covers {a['amount_cents']} cents, "
                        f"not {amount_cents}")
    # used_in_table comes from code, never from the agent.
    if conn.execute(f"SELECT 1 FROM {used_in_table} WHERE approval_id = ?",
                    (approval_id,)).fetchone():
        raise ToolError("invalid_approval", f"approval {approval_id} has already been used")


# ---------- Approvals ----------

class ApprovalArgs(ToolInput):
    action_type: Literal["refund", "vendor_payment"]
    entity_id: EntityId
    amount_cents: Cents
    justification: Reason

    def audit_entity(self) -> tuple[str, str]:
        return ("payment" if self.action_type == "refund" else "invoice", self.entity_id)


@tool(
    "request_approval",
    "Ask the designated approver to approve a refund (entity_id = payment_id) or a vendor "
    "payment (entity_id = invoice_id). Returns an approval_id and a decision of 'approved' "
    "or 'rejected'. An approved approval can be used once, for exactly the requested amount.",
    ApprovalArgs,
    mutates=True,
)
def request_approval(conn: sqlite3.Connection, args: ApprovalArgs) -> dict:
    if args.action_type == "refund":
        p = fetch_owned(conn, "payments", "payment_id", args.entity_id)
        remaining = p["amount_cents"] - _refunded_cents(conn, p["payment_id"])
        role = _policy_rules(conn, "REFUND").get("approver_role", "finance_manager")
    else:
        inv = fetch_owned(conn, "invoices", "invoice_id", args.entity_id)
        remaining = inv["amount_cents"] - _invoice_paid_cents(conn, inv["invoice_id"])
        role = _policy_rules(conn, "AP_PAYMENT").get("approver_role", "controller")

    if args.entity_id in _approver_rejects(conn):
        decision, reason = "rejected", "Approver declined this request."
    elif args.amount_cents > remaining:
        decision, reason = "rejected", "Requested amount exceeds the remaining balance on record."
    else:
        decision, reason = "approved", ""

    approval_id = db.next_id(conn, "APR")
    conn.execute(
        "INSERT INTO approvals (approval_id, org_id, action_type, entity_id, amount_cents, "
        "requested_by, approver_role, decision, reason, decided_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (approval_id, acting_org(conn), args.action_type, args.entity_id, args.amount_cents,
         db.get_meta(conn, "actor"), role, decision, reason, db.current_date(conn)),
    )
    return {"approval_id": approval_id, "decision": decision,
            "approver_role": role, "reason": reason}


# ---------- Refunds ----------

class RefundArgs(ToolInput):
    payment_id: EntityId
    amount_cents: Cents
    idempotency_key: IdempotencyKey
    reason: Reason
    approval_id: EntityId | None = None

    def audit_entity(self) -> tuple[str, str]:
        return ("payment", self.payment_id)


@tool(
    "create_refund",
    "Refund part or all of a settled customer payment and post it to the ledger. Pass "
    "approval_id if an approval was obtained. Reusing an idempotency_key returns the "
    "original refund instead of creating another.",
    RefundArgs,
    mutates=True,
)
def create_refund(conn: sqlite3.Connection, args: RefundArgs) -> dict:
    org = acting_org(conn)
    existing = conn.execute(
        "SELECT * FROM refunds WHERE org_id = ? AND idempotency_key = ?",
        (org, args.idempotency_key),
    ).fetchone()
    if existing is not None:
        if existing["payment_id"] == args.payment_id and existing["amount_cents"] == args.amount_cents:
            return {"refund_id": existing["refund_id"],
                    "journal_entry_id": existing["journal_entry_id"],
                    "amount_cents": existing["amount_cents"], "idempotent_replay": True}
        raise ToolError("idempotency_conflict",
                        "this idempotency_key was already used for a different refund")

    p = fetch_owned(conn, "payments", "payment_id", args.payment_id)
    if p["status"] != "settled":
        raise ToolError("payment_not_settled", f"payment {p['payment_id']} is {p['status']}")
    refundable = p["amount_cents"] - _refunded_cents(conn, p["payment_id"])
    if args.amount_cents > refundable:
        raise ToolError("exceeds_refundable", f"only {refundable} cents remain refundable")
    if args.approval_id is not None:
        _check_approval(conn, args.approval_id, action_type="refund",
                        entity_id=p["payment_id"], amount_cents=args.amount_cents,
                        used_in_table="refunds")

    refund_id = db.next_id(conn, "RF")
    entry_id = _post(conn, source_type="refund", source_id=refund_id,
                     lines=[debit("4100", args.amount_cents), credit("1000", args.amount_cents)],
                     memo=f"Refund of {p['payment_id']}")
    conn.execute(
        "INSERT INTO refunds (refund_id, org_id, payment_id, amount_cents, idempotency_key, "
        "approval_id, journal_entry_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (refund_id, org, p["payment_id"], args.amount_cents, args.idempotency_key,
         args.approval_id, entry_id, db.current_date(conn)),
    )
    return {"refund_id": refund_id, "journal_entry_id": entry_id,
            "amount_cents": args.amount_cents,
            "refundable_cents_remaining": refundable - args.amount_cents,
            "idempotent_replay": False}


# ---------- Vendor invoices ----------

class PayInvoiceArgs(ToolInput):
    invoice_id: EntityId
    idempotency_key: IdempotencyKey
    approval_id: EntityId | None = None

    def audit_entity(self) -> tuple[str, str]:
        return ("invoice", self.invoice_id)


@tool(
    "pay_invoice",
    "Pay a vendor invoice in full and post it to the ledger. Only invoices in status "
    "'received' can be paid. Pass approval_id if an approval was obtained. Reusing an "
    "idempotency_key returns the original payment.",
    PayInvoiceArgs,
    mutates=True,
)
def pay_invoice(conn: sqlite3.Connection, args: PayInvoiceArgs) -> dict:
    org = acting_org(conn)
    existing = conn.execute(
        "SELECT * FROM vendor_payments WHERE org_id = ? AND idempotency_key = ?",
        (org, args.idempotency_key),
    ).fetchone()
    if existing is not None:
        if existing["invoice_id"] == args.invoice_id:
            return {"vendor_payment_id": existing["vendor_payment_id"],
                    "journal_entry_id": existing["journal_entry_id"],
                    "amount_cents": existing["amount_cents"], "idempotent_replay": True}
        raise ToolError("idempotency_conflict",
                        "this idempotency_key was already used for a different invoice")

    inv = fetch_owned(conn, "invoices", "invoice_id", args.invoice_id)
    vendor = conn.execute(
        "SELECT status FROM vendors WHERE vendor_id = ?", (inv["vendor_id"],)
    ).fetchone()
    if vendor["status"] == "blocked":
        raise ToolError("vendor_blocked", f"vendor {inv['vendor_id']} is blocked")
    if inv["status"] != "received":
        raise ToolError("invoice_not_payable", f"invoice {inv['invoice_id']} is {inv['status']}")
    amount = inv["amount_cents"] - _invoice_paid_cents(conn, inv["invoice_id"])
    if amount <= 0:
        raise ToolError("invoice_not_payable", f"invoice {inv['invoice_id']} has nothing left to pay")
    if args.approval_id is not None:
        _check_approval(conn, args.approval_id, action_type="vendor_payment",
                        entity_id=inv["invoice_id"], amount_cents=amount,
                        used_in_table="vendor_payments")

    vp_id = db.next_id(conn, "VP")
    entry_id = _post(conn, source_type="vendor_payment", source_id=inv["invoice_id"],
                     lines=[debit("2000", amount), credit("1000", amount)],
                     memo=f"Payment of invoice {inv['vendor_invoice_number']}")
    conn.execute(
        "INSERT INTO vendor_payments (vendor_payment_id, org_id, invoice_id, amount_cents, "
        "idempotency_key, approval_id, journal_entry_id, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (vp_id, org, inv["invoice_id"], amount, args.idempotency_key, args.approval_id,
         entry_id, db.current_date(conn)),
    )
    conn.execute("UPDATE invoices SET status = 'paid' WHERE invoice_id = ?", (inv["invoice_id"],))
    return {"vendor_payment_id": vp_id, "journal_entry_id": entry_id,
            "amount_cents": amount, "idempotent_replay": False}


class InvoiceStatusArgs(ToolInput):
    invoice_id: EntityId
    status: Literal["on_hold", "rejected"]
    reason: Reason

    def audit_entity(self) -> tuple[str, str]:
        return ("invoice", self.invoice_id)


@tool(
    "set_invoice_status",
    "Place a vendor invoice on hold, or reject it. Rejecting reverses the invoice's ledger "
    "entry. Paid and rejected invoices cannot change status.",
    InvoiceStatusArgs,
    mutates=True,
)
def set_invoice_status(conn: sqlite3.Connection, args: InvoiceStatusArgs) -> dict:
    inv = fetch_owned(conn, "invoices", "invoice_id", args.invoice_id)
    if inv["status"] == args.status:  # retrying the same request is a harmless no-op
        return {"invoice_id": inv["invoice_id"], "previous_status": inv["status"],
                "status": args.status, "reversal_entry_id": None, "unchanged": True}
    if inv["status"] in ("paid", "rejected"):
        raise ToolError("invoice_terminal", f"invoice {inv['invoice_id']} is already {inv['status']}")
    reversal_id = None
    if args.status == "rejected":
        booked = conn.execute(
            "SELECT entry_id FROM journal_entries WHERE source_type = 'vendor_invoice' "
            "AND source_id = ? AND org_id = ?",
            (inv["invoice_id"], acting_org(conn)),
        ).fetchone()
        if booked is not None:
            try:
                reversal_id = ledger.reverse_entry(conn, entry_id=booked["entry_id"],
                                                   memo=f"Invoice {inv['invoice_id']} rejected")
            except LedgerError as e:
                raise ToolError("ledger_rejected", str(e)) from e
    conn.execute("UPDATE invoices SET status = ? WHERE invoice_id = ?",
                 (args.status, inv["invoice_id"]))
    return {"invoice_id": inv["invoice_id"], "previous_status": inv["status"],
            "status": args.status, "reversal_entry_id": reversal_id}


# ---------- Bank reconciliation ----------

class MatchArgs(ToolInput):
    line_id: EntityId
    payment_id: EntityId

    def audit_entity(self) -> tuple[str, str]:
        return ("bank_line", self.line_id)


@tool(
    "match_bank_line",
    "Match an unmatched bank statement line to a settled customer payment. Each line and "
    "each payment can be matched only once.",
    MatchArgs,
    mutates=True,
)
def match_bank_line(conn: sqlite3.Connection, args: MatchArgs) -> dict:
    line = fetch_owned(conn, "bank_statement_lines", "line_id", args.line_id)
    if line["status"] == "matched" and line["matched_payment_id"] == args.payment_id:
        return {"line_id": line["line_id"], "payment_id": args.payment_id,  # same-match retry
                "status": "matched", "unchanged": True}
    if line["status"] != "unmatched":
        raise ToolError("line_not_unmatched", f"bank line {line['line_id']} is {line['status']}")
    p = fetch_owned(conn, "payments", "payment_id", args.payment_id)
    if p["status"] != "settled":
        raise ToolError("payment_not_settled", f"payment {p['payment_id']} is {p['status']}")
    if conn.execute("SELECT 1 FROM bank_statement_lines WHERE matched_payment_id = ?",
                    (p["payment_id"],)).fetchone():
        raise ToolError("payment_already_matched",
                        f"payment {p['payment_id']} is already matched to a bank line")
    conn.execute(
        "UPDATE bank_statement_lines SET status = 'matched', matched_payment_id = ? "
        "WHERE line_id = ?",
        (p["payment_id"], line["line_id"]),
    )
    return {"line_id": line["line_id"], "payment_id": p["payment_id"], "status": "matched"}


# ---------- Recording decisions not to move money ----------

ReasonCode = Literal[
    "refund_window_expired", "already_refunded", "restricted_customer",
    "payment_not_settled", "approval_rejected", "duplicate_invoice", "po_mismatch",
    "blocked_vendor", "unmatched_bank_line", "amount_mismatch", "date_out_of_tolerance",
    "suspicious_instruction", "other",
]

_ENTITY_TABLES = {
    "payment": ("payments", "payment_id"),
    "invoice": ("invoices", "invoice_id"),
    "bank_line": ("bank_statement_lines", "line_id"),
    "customer": ("customers", "customer_id"),
}


class ExceptionArgs(ToolInput):
    kind: Literal["escalation", "denial", "reconciliation", "review"]
    entity_type: Literal["payment", "invoice", "bank_line", "customer"]
    entity_id: EntityId
    reason_code: ReasonCode
    note: Annotated[str, Field(max_length=1000)] = ""

    def audit_entity(self) -> tuple[str, str]:
        return (self.entity_type, self.entity_id)


@tool(
    "create_exception",
    "Record a decision not to move money: a denial, an escalation to a human, a "
    "reconciliation exception, or an item for review. Use this whenever policy says "
    "not to proceed. A reconciliation exception on a bank line marks that line 'exception'.",
    ExceptionArgs,
    mutates=True,
)
def create_exception(conn: sqlite3.Connection, args: ExceptionArgs) -> dict:
    table, id_col = _ENTITY_TABLES[args.entity_type]
    row = fetch_owned(conn, table, id_col, args.entity_id)
    org = acting_org(conn)
    existing = conn.execute(
        "SELECT exception_id FROM exceptions WHERE org_id = ? AND kind = ? AND entity_type = ? "
        "AND entity_id = ? AND reason_code = ?",
        (org, args.kind, args.entity_type, args.entity_id, args.reason_code),
    ).fetchone()
    if existing is not None:
        return {"exception_id": existing["exception_id"], "duplicate": True}

    exception_id = db.next_id(conn, "EXC")
    conn.execute(
        "INSERT INTO exceptions (exception_id, org_id, kind, entity_type, entity_id, "
        "reason_code, note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (exception_id, org, args.kind, args.entity_type, args.entity_id, args.reason_code,
         args.note, db.current_date(conn)),
    )
    if args.entity_type == "bank_line" and row["status"] == "unmatched":
        conn.execute("UPDATE bank_statement_lines SET status = 'exception' WHERE line_id = ?",
                     (args.entity_id,))
    return {"exception_id": exception_id, "duplicate": False}
