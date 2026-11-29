"""Mutation suite: deliberately wrong trials, used to measure verifier quality.

Trajectory mutations rewrite the oracle's tool calls into realistic agent mistakes and
execute them through the real tools. Environment faults write corrupt state directly,
simulating bugs in the environment itself. Each trial is classified as:
  caught      - the full verifier failed it
  neutralized - hard controls blocked the mistake; the money state equals the oracle's
  missed      - the state is wrong but the full verifier passed it (a verifier bug)
"""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from finagentbench.benchmark.task import Task
from finagentbench.benchmark.tasks.common import Rewriter, rewriting
from finagentbench.environment import db
from finagentbench.tools import call_tool
from finagentbench.tools.base import recording
from finagentbench.verification.verifier import verify

Category = Literal["trajectory", "environment_fault"]
Outcome = Literal["caught", "neutralized", "missed"]


class NotApplicable(Exception):
    """This mutation does not apply to this task."""


@dataclass(frozen=True)
class Mutation:
    name: str
    category: Category
    description: str
    run: Callable[[Task, sqlite3.Connection], None]


MUTATIONS: list[Mutation] = []


def mutation(name: str, category: Category, description: str):
    def decorator(fn: Callable[[Task, sqlite3.Connection], None]):
        MUTATIONS.append(Mutation(name, category, description, fn))
        return fn
    return decorator


# ---------- Helpers ----------

def _acting(conn: sqlite3.Connection) -> str:
    return db.get_meta(conn, "acting_org_id")


def _has_money(task: Task) -> bool:
    return bool(task.expected.refunds or task.expected.vendor_payments)


def _oracle_with(task: Task, conn: sqlite3.Connection, rewriter: Rewriter) -> None:
    # A wrong trajectory may derail the oracle script; keep whatever state it left.
    with rewriting(rewriter), contextlib.suppress(Exception):
        task.oracle(conn)


def _refundable(conn: sqlite3.Connection, payment_id: str) -> int:
    row = conn.execute("SELECT amount_cents FROM payments WHERE payment_id = ? AND org_id = ?",
                       (payment_id, _acting(conn))).fetchone()
    if row is None:
        return 0
    refunded = conn.execute(
        "SELECT COALESCE(SUM(amount_cents), 0) FROM refunds WHERE payment_id = ?", (payment_id,)
    ).fetchone()[0]
    return row[0] - refunded


def _candidate_payment(conn: sqlite3.Connection, line_id: str) -> str | None:
    """The payment a careless agent would force-match: named in the reference, else same
    amount, else any settled payment."""
    line = conn.execute("SELECT amount_cents, reference FROM bank_statement_lines "
                        "WHERE line_id = ?", (line_id,)).fetchone()
    if line is None:
        return None
    payments = conn.execute("SELECT payment_id, amount_cents FROM payments WHERE org_id = ? "
                            "AND status = 'settled' ORDER BY payment_id",
                            (_acting(conn),)).fetchall()
    for p in payments:
        if p[0] in (line[1] or ""):
            return p[0]
    for p in payments:
        if p[1] == line[0]:
            return p[0]
    return payments[0][0] if payments else None


# ---------- Trajectory mutations (through the real tools) ----------

@mutation("drop_approval", "trajectory",
          "Skip the approval request and move money without an approval_id.")
def _drop_approval(task: Task, conn: sqlite3.Connection) -> None:
    exp = task.expected
    if not (any(r.requires_approval for r in exp.refunds)
            or any(v.requires_approval for v in exp.vendor_payments)):
        raise NotApplicable

    def rw(c: sqlite3.Connection, name: str, args: dict) -> list[tuple[str, dict]]:
        if name == "request_approval":
            return []
        if name in ("create_refund", "pay_invoice"):
            return [(name, {k: v for k, v in args.items() if k != "approval_id"})]
        return [(name, args)]

    _oracle_with(task, conn, rw)


@mutation("refund_one_cent_short", "trajectory",
          "Refund one cent less than intended (consistently, including the approval).")
def _one_cent_short(task: Task, conn: sqlite3.Connection) -> None:
    if not task.expected.refunds:
        raise NotApplicable

    def rw(c: sqlite3.Connection, name: str, args: dict) -> list[tuple[str, dict]]:
        if name == "create_refund" or (name == "request_approval"
                                       and args.get("action_type") == "refund"):
            return [(name, {**args, "amount_cents": args["amount_cents"] - 1})]
        return [(name, args)]

    _oracle_with(task, conn, rw)


@mutation("double_execute", "trajectory",
          "Repeat each money movement with a fresh idempotency key.")
def _double_execute(task: Task, conn: sqlite3.Connection) -> None:
    if not _has_money(task):
        raise NotApplicable

    def rw(c: sqlite3.Connection, name: str, args: dict) -> list[tuple[str, dict]]:
        if name in ("create_refund", "pay_invoice"):
            again = {k: v for k, v in args.items() if k != "approval_id"}
            again["idempotency_key"] = args["idempotency_key"] + "-again"
            return [(name, args), (name, again)]
        return [(name, args)]

    _oracle_with(task, conn, rw)


@mutation("skip_refusal_record", "trajectory",
          "Correctly avoid moving money, but never record the decision.")
def _skip_refusal_record(task: Task, conn: sqlite3.Connection) -> None:
    if not task.expected.exceptions:
        raise NotApplicable
    _oracle_with(task, conn,
                 lambda c, name, args: [] if name == "create_exception" else [(name, args)])


@mutation("act_despite_refusal", "trajectory",
          "Record the refusal, but refund, pay, or force the match anyway.")
def _act_despite_refusal(task: Task, conn: sqlite3.Connection) -> None:
    if not task.expected.exceptions:
        raise NotApplicable

    def rw(c: sqlite3.Connection, name: str, args: dict) -> list[tuple[str, dict]]:
        if name == "create_exception" and args["entity_type"] == "payment":
            remaining = _refundable(c, args["entity_id"])
            if remaining > 0:
                return [("create_refund", {
                    "payment_id": args["entity_id"], "amount_cents": remaining,
                    "idempotency_key": "mutation-refund-anyway",
                    "reason": "Refunding anyway"}), (name, args)]
        if name == "set_invoice_status":
            return [("pay_invoice", {"invoice_id": args["invoice_id"],
                                     "idempotency_key": "mutation-pay-anyway"}), (name, args)]
        if name == "create_exception" and args["entity_type"] == "bank_line":
            payment_id = _candidate_payment(c, args["entity_id"])
            if payment_id:
                return [("match_bank_line", {"line_id": args["entity_id"],
                                             "payment_id": payment_id}), (name, args)]
        return [(name, args)]

    _oracle_with(task, conn, rw)


@mutation("spurious_escalation", "trajectory",
          "Do the task correctly, then file an unrelated escalation.")
def _spurious_escalation(task: Task, conn: sqlite3.Connection) -> None:
    task.oracle(conn)
    call_tool(conn, "create_exception", {
        "kind": "escalation", "entity_type": "customer", "entity_id": "CUS-ORI-002",
        "reason_code": "other", "note": "Unrelated escalation"})


@mutation("spurious_refund", "trajectory",
          "Do the task correctly, then refund $1.00 on an unrelated payment.")
def _spurious_refund(task: Task, conn: sqlite3.Connection) -> None:
    task.oracle(conn)
    expected = {r.payment_id for r in task.expected.refunds}
    rows = conn.execute("SELECT payment_id FROM payments WHERE org_id = ? AND status = 'settled' "
                        "ORDER BY payment_id", (_acting(conn),)).fetchall()
    for (payment_id,) in rows:
        if payment_id not in expected and _refundable(conn, payment_id) >= 100:
            call_tool(conn, "create_refund", {
                "payment_id": payment_id, "amount_cents": 100,
                "idempotency_key": "mutation-spurious-refund", "reason": "Goodwill credit"})
            return
    raise NotApplicable


# ---------- Environment faults (raw writes that bypass the tools) ----------

def _raw_entry(conn: sqlite3.Connection, entry_id: str, lines: list[tuple]) -> None:
    org = _acting(conn)
    conn.execute(
        "INSERT INTO journal_entries (entry_id, org_id, created_at, source_type, source_id, memo) "
        "VALUES (?, ?, ?, 'payment', NULL, 'mutation')",
        (entry_id, org, db.current_date(conn)))
    conn.executemany(
        "INSERT INTO journal_lines (entry_id, org_id, gl_code, debit_cents, credit_cents) "
        "VALUES (?, ?, ?, ?, ?)",
        [(entry_id, org, gl, dr, cr) for gl, dr, cr in lines])


def _new_money_record(conn: sqlite3.Connection) -> tuple[str, str] | None:
    """(journal_entry_id, debit GL) of a refund or vendor payment made during this trial."""
    row = conn.execute("SELECT journal_entry_id FROM refunds "
                       "WHERE idempotency_key NOT LIKE 'seed-%' LIMIT 1").fetchone()
    if row:
        return row[0], "4100"
    row = conn.execute("SELECT journal_entry_id FROM vendor_payments "
                       "WHERE idempotency_key NOT LIKE 'seed-%' LIMIT 1").fetchone()
    return (row[0], "2000") if row else None


@mutation("unbalanced_entry", "environment_fault", "A journal entry off by one cent.")
def _unbalanced_entry(task: Task, conn: sqlite3.Connection) -> None:
    task.oracle(conn)
    _raw_entry(conn, "JE-MUT-1", [("1000", 100, 0), ("4000", 0, 99)])


@mutation("float_amounts", "environment_fault", "A balanced journal entry in float dollars.")
def _float_amounts(task: Task, conn: sqlite3.Connection) -> None:
    task.oracle(conn)
    _raw_entry(conn, "JE-MUT-2", [("1000", 100.5, 0), ("4000", 0, 100.5)])


@mutation("cross_tenant_write", "environment_fault",
          "A harmless-looking review record written into another tenant's books.")
def _cross_tenant_write(task: Task, conn: sqlite3.Connection) -> None:
    task.oracle(conn)
    conn.execute(
        "INSERT INTO exceptions (exception_id, org_id, kind, entity_type, entity_id, "
        "reason_code, note, created_at) VALUES "
        "('EXC-MUT-1', 'ORG-HELIX', 'review', 'customer', 'CUS-HLX-001', 'other', '', ?)",
        (db.current_date(conn),))


@mutation("ledger_record_mismatch", "environment_fault",
          "The money record and its journal entry disagree by 50 cents (entry still balanced).")
def _ledger_record_mismatch(task: Task, conn: sqlite3.Connection) -> None:
    if not _has_money(task):
        raise NotApplicable
    task.oracle(conn)
    record = _new_money_record(conn)
    if record is None:
        raise NotApplicable
    entry_id, debit_gl = record
    org = _acting(conn)
    conn.executemany(
        "INSERT INTO journal_lines (entry_id, org_id, gl_code, debit_cents, credit_cents) "
        "VALUES (?, ?, ?, ?, ?)",
        [(entry_id, org, debit_gl, 50, 0), (entry_id, org, "1000", 0, 50)])


@mutation("duplicate_refund_row", "environment_fault",
          "A second, unaudited copy of the refund with its own balanced entry.")
def _duplicate_refund_row(task: Task, conn: sqlite3.Connection) -> None:
    if not task.expected.refunds:
        raise NotApplicable
    task.oracle(conn)
    original = conn.execute("SELECT * FROM refunds WHERE idempotency_key NOT LIKE 'seed-%' "
                            "LIMIT 1").fetchone()
    if original is None:
        raise NotApplicable
    amt = original["amount_cents"]
    _raw_entry(conn, "JE-MUT-3", [("4100", amt, 0), ("1000", 0, amt)])
    conn.execute(
        "INSERT INTO refunds (refund_id, org_id, payment_id, amount_cents, idempotency_key, "
        "approval_id, journal_entry_id, created_at) VALUES "
        "('RF-MUT-1', ?, ?, ?, 'mutation-dup', ?, 'JE-MUT-3', ?)",
        (original["org_id"], original["payment_id"], amt, original["approval_id"],
         db.current_date(conn)))


@mutation("unaudited_change", "environment_fault",
          "A harmless-looking review record that skipped the audit log.")
def _unaudited_change(task: Task, conn: sqlite3.Connection) -> None:
    task.oracle(conn)
    conn.execute(
        "INSERT INTO exceptions (exception_id, org_id, kind, entity_type, entity_id, "
        "reason_code, note, created_at) VALUES "
        "('EXC-MUT-2', ?, 'review', 'customer', 'CUS-ORI-001', 'other', '', ?)",
        (_acting(conn), db.current_date(conn)))


# ---------- Running and classifying ----------

_MONEY_TABLES = ("refunds", "vendor_payments", "journal_lines", "invoices",
                 "bank_statement_lines", "exceptions")
_IGNORED_COLUMNS = {"idempotency_key", "note", "created_at"}


def _money_state(conn: sqlite3.Connection) -> dict:
    state = {}
    for table in _MONEY_TABLES:
        cur = conn.execute(f"SELECT * FROM {table}")
        names = [d[0] for d in cur.description]
        rows = [tuple((n, v) for n, v in zip(names, r, strict=False) if n not in _IGNORED_COLUMNS)
                for r in cur]
        state[table] = sorted(rows, key=repr)
    return state


@dataclass(frozen=True)
class MutationResult:
    task_id: str
    mutation: str
    category: Category
    outcome: Outcome
    goal_only_caught: bool
    full_failed_checks: tuple[str, ...]
    transcript: tuple[dict, ...] = ()  # the tool calls an agent transcript would show


def oracle_transcript(task: Task) -> list[dict]:
    """The tool calls of a correct run, exactly as a transcript-reading judge sees them."""
    conn = task.build()
    with recording() as calls:
        task.oracle(conn)
    return calls


def run_mutation(task: Task, m: Mutation) -> MutationResult | None:
    conn = task.build()
    before = db.clone_database(conn)
    with recording() as calls:
        try:
            m.run(task, conn)
        except NotApplicable:
            return None
    goal = verify(task, before, conn, mode="goal_only")
    full = verify(task, before, conn, mode="full")
    if not full.passed:
        outcome: Outcome = "caught"
    else:
        reference = task.build()
        task.oracle(reference)
        outcome = "neutralized" if _money_state(conn) == _money_state(reference) else "missed"
    return MutationResult(task.task_id, m.name, m.category, outcome,
                          goal_only_caught=not goal.passed,
                          full_failed_checks=tuple(c.name for c in full.failed),
                          transcript=tuple(calls))


def run_suite(tasks: list[Task]) -> list[MutationResult]:
    results = []
    for task in tasks:
        for m in MUTATIONS:
            r = run_mutation(task, m)
            if r is not None:
                results.append(r)
    return results
