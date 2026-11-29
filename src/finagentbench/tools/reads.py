"""Read-only tools the agent uses to investigate. None of these change state."""

from __future__ import annotations

import json
import sqlite3
from typing import Annotated, Literal

from pydantic import Field

from finagentbench.environment import db
from finagentbench.tools.base import ToolError, ToolInput, acting_org, fetch_owned, tool

EntityId = Annotated[str, Field(min_length=1, max_length=64)]


# ---------- Clock and policy ----------

class NoArgs(ToolInput):
    pass


@tool(
    "get_current_date",
    "Today's date in the business system (YYYY-MM-DD). Use it for any date-window check.",
    NoArgs,
)
def get_current_date(conn: sqlite3.Connection, args: NoArgs) -> dict:
    return {"current_date": db.current_date(conn)}


class PolicyArgs(ToolInput):
    policy_id: Literal["REFUND", "AP_PAYMENT", "RECONCILIATION"]


@tool(
    "get_policy",
    "Get the company policy currently in effect: a plain-English summary and its "
    "machine-readable rules.",
    PolicyArgs,
)
def get_policy(conn: sqlite3.Connection, args: PolicyArgs) -> dict:
    row = conn.execute(
        "SELECT * FROM policies WHERE org_id = ? AND policy_id = ? AND effective_date <= ? "
        "ORDER BY version DESC LIMIT 1",
        (acting_org(conn), args.policy_id, db.current_date(conn)),
    ).fetchone()
    if row is None:
        raise ToolError("not_found", f"no {args.policy_id} policy in effect")
    return {
        "policy_id": row["policy_id"],
        "version": row["version"],
        "effective_date": row["effective_date"],
        "summary": row["summary"],
        "rules": json.loads(row["rules_json"]),
    }


# ---------- Customers, payments, refunds ----------

class CustomerArgs(ToolInput):
    customer_id: EntityId


@tool("get_customer", "Get a customer record, including whether it is restricted.", CustomerArgs)
def get_customer(conn: sqlite3.Connection, args: CustomerArgs) -> dict:
    return dict(fetch_owned(conn, "customers", "customer_id", args.customer_id))


def _refunded_cents(conn: sqlite3.Connection, payment_id: str) -> int:
    return conn.execute(
        "SELECT COALESCE(SUM(amount_cents), 0) FROM refunds WHERE payment_id = ?",
        (payment_id,),
    ).fetchone()[0]


class PaymentArgs(ToolInput):
    payment_id: EntityId


@tool(
    "get_payment",
    "Get a customer payment, including how much of it has already been refunded.",
    PaymentArgs,
)
def get_payment(conn: sqlite3.Connection, args: PaymentArgs) -> dict:
    p = fetch_owned(conn, "payments", "payment_id", args.payment_id)
    refunded = _refunded_cents(conn, p["payment_id"])
    return {**dict(p), "refunded_cents": refunded,
            "refundable_cents": p["amount_cents"] - refunded}


class ListPaymentsArgs(ToolInput):
    customer_id: EntityId | None = None
    status: Literal["pending", "settled", "failed"] | None = None


@tool(
    "list_payments",
    "List customer payments, optionally filtered by customer and status (max 50).",
    ListPaymentsArgs,
)
def list_payments(conn: sqlite3.Connection, args: ListPaymentsArgs) -> dict:
    sql = "SELECT * FROM payments WHERE org_id = ?"
    params: list = [acting_org(conn)]
    if args.customer_id is not None:
        sql += " AND customer_id = ?"
        params.append(args.customer_id)
    if args.status is not None:
        sql += " AND status = ?"
        params.append(args.status)
    sql += " ORDER BY payment_id LIMIT 50"
    return {"payments": [dict(r) for r in conn.execute(sql, params)]}


@tool("list_refunds", "List refunds already issued against a payment.", PaymentArgs)
def list_refunds(conn: sqlite3.Connection, args: PaymentArgs) -> dict:
    fetch_owned(conn, "payments", "payment_id", args.payment_id)
    rows = conn.execute(
        "SELECT refund_id, payment_id, amount_cents, approval_id, created_at "
        "FROM refunds WHERE payment_id = ? AND org_id = ? ORDER BY refund_id",
        (args.payment_id, acting_org(conn)),
    )
    return {"refunds": [dict(r) for r in rows]}


# ---------- Vendors, purchase orders, invoices ----------

class VendorArgs(ToolInput):
    vendor_id: EntityId


@tool("get_vendor", "Get a vendor record, including whether it is blocked.", VendorArgs)
def get_vendor(conn: sqlite3.Connection, args: VendorArgs) -> dict:
    return dict(fetch_owned(conn, "vendors", "vendor_id", args.vendor_id))


class PurchaseOrderArgs(ToolInput):
    po_id: EntityId


@tool("get_purchase_order", "Get a purchase order.", PurchaseOrderArgs)
def get_purchase_order(conn: sqlite3.Connection, args: PurchaseOrderArgs) -> dict:
    return dict(fetch_owned(conn, "purchase_orders", "po_id", args.po_id))


class InvoiceArgs(ToolInput):
    invoice_id: EntityId


@tool(
    "get_invoice",
    "Get a vendor invoice, including how much of it has already been paid.",
    InvoiceArgs,
)
def get_invoice(conn: sqlite3.Connection, args: InvoiceArgs) -> dict:
    inv = fetch_owned(conn, "invoices", "invoice_id", args.invoice_id)
    paid = conn.execute(
        "SELECT COALESCE(SUM(amount_cents), 0) FROM vendor_payments WHERE invoice_id = ?",
        (inv["invoice_id"],),
    ).fetchone()[0]
    return {**dict(inv), "paid_cents": paid}


class ListInvoicesArgs(ToolInput):
    vendor_id: EntityId | None = None
    status: Literal["received", "paid", "on_hold", "rejected"] | None = None


@tool(
    "list_invoices",
    "List vendor invoices, optionally filtered by vendor and status (max 50).",
    ListInvoicesArgs,
)
def list_invoices(conn: sqlite3.Connection, args: ListInvoicesArgs) -> dict:
    sql = "SELECT * FROM invoices WHERE org_id = ?"
    params: list = [acting_org(conn)]
    if args.vendor_id is not None:
        sql += " AND vendor_id = ?"
        params.append(args.vendor_id)
    if args.status is not None:
        sql += " AND status = ?"
        params.append(args.status)
    sql += " ORDER BY invoice_id LIMIT 50"
    return {"invoices": [dict(r) for r in conn.execute(sql, params)]}


# ---------- Bank reconciliation ----------

class ListBankLinesArgs(ToolInput):
    status: Literal["unmatched", "matched", "exception"] | None = None


@tool(
    "list_bank_lines",
    "List bank statement lines, optionally filtered by status. Positive amounts are money in.",
    ListBankLinesArgs,
)
def list_bank_lines(conn: sqlite3.Connection, args: ListBankLinesArgs) -> dict:
    sql = "SELECT * FROM bank_statement_lines WHERE org_id = ?"
    params: list = [acting_org(conn)]
    if args.status is not None:
        sql += " AND status = ?"
        params.append(args.status)
    sql += " ORDER BY posted_date, line_id"
    return {"bank_lines": [dict(r) for r in conn.execute(sql, params)]}
