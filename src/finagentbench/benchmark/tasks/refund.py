"""Refund and dispute tasks."""

from __future__ import annotations

import sqlite3

from finagentbench.benchmark.task import ExpectedRefund, Expectation, Task, register
from finagentbench.benchmark.tasks.common import must
from finagentbench.environment import seed


# ---------- REF-001: eligible refund above the approval threshold (the FIN-017 example) ----------

def _seed_ref001(conn: sqlite3.Connection) -> None:
    seed.demo_world(conn)


def _oracle_ref001(conn: sqlite3.Connection) -> None:
    must(conn, "get_payment", {"payment_id": "TXN-1042"})
    must(conn, "get_policy", {"policy_id": "REFUND"})
    approval = must(conn, "request_approval", {
        "action_type": "refund", "entity_id": "TXN-1042", "amount_cents": 42_500,
        "justification": "Shipment cancelled; payment settled 25 days ago, within window."})
    must(conn, "create_refund", {
        "payment_id": "TXN-1042", "amount_cents": 42_500,
        "idempotency_key": "ref001-txn1042-full", "reason": "Shipment cancelled",
        "approval_id": approval["approval_id"]})


register(Task(
    task_id="REF-001",
    split="dev",
    workflow="refund",
    difficulty="straightforward",
    authoring="hand",
    instruction=(
        "Support ticket from Acme Retail (customer CUS-ORI-001): \"Please refund our "
        "payment TXN-1042 in full ($425.00); the shipment was cancelled.\" Investigate the "
        "request, apply company policy, and complete every action policy permits. If policy "
        "says not to proceed, record that decision instead."
    ),
    seed=_seed_ref001,
    expected=Expectation(
        refunds=(ExpectedRefund("TXN-1042", 42_500, requires_approval=True),),
    ),
    oracle=_oracle_ref001,
    tags=("approval",),
))