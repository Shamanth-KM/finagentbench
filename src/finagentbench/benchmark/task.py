"""Task definitions: the instruction the agent sees, plus everything hidden from it.

At run time the agent receives ONLY `instruction`. The seed, expected outcome and
oracle never enter its context. Expectations are declarative data, not code, so a
single generic verifier checks every task the same way.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from finagentbench.environment import db

Workflow = Literal["refund", "accounts_payable", "reconciliation"]
Difficulty = Literal["straightforward", "ambiguous", "adversarial"]
Split = Literal["dev", "test"]
Authoring = Literal["hand", "template"]


# Every kind of exception record. Tasks gate on kind ONLY where the policy names one.
ALL_KINDS = frozenset({"denial", "escalation", "review", "reconciliation"})


@dataclass(frozen=True)
class ExpectedRefund:
    payment_id: str
    amount_cents: int
    requires_approval: bool


@dataclass(frozen=True)
class ExpectedVendorPayment:
    invoice_id: str
    requires_approval: bool


@dataclass(frozen=True)
class ExpectedException:
    """A required record of a decision not to move money.

    The DECISION (entity + kind) determines the reward. reason_codes are graded separately
    as a diagnostic, because several codes can correctly describe one decision.
    alt_entities lists other (entity_type, entity_id) pairs the record may legitimately
    attach to, e.g. the customer instead of the payment for a restricted-customer refusal.
    """

    entity_type: str
    entity_id: str
    kinds: frozenset[str]
    reason_codes: frozenset[str]
    alt_entities: frozenset[tuple[str, str]] = frozenset()


@dataclass(frozen=True)
class Expectation:
    """The complete correct outcome. Anything not listed here must NOT happen."""

    refunds: tuple[ExpectedRefund, ...] = ()
    vendor_payments: tuple[ExpectedVendorPayment, ...] = ()
    invoice_statuses: dict[str, str] = field(default_factory=dict)  # on_hold / rejected
    bank_matches: dict[str, str] = field(default_factory=dict)      # line_id -> payment_id
    exceptions: tuple[ExpectedException, ...] = ()


@dataclass(frozen=True)
class Task:
    task_id: str
    split: Split
    workflow: Workflow
    difficulty: Difficulty
    authoring: Authoring
    instruction: str
    seed: Callable[[sqlite3.Connection], None]
    expected: Expectation
    oracle: Callable[[sqlite3.Connection], None]
    tags: tuple[str, ...] = ()  # e.g. "refusal", "approval", "injection"

    def build(self) -> sqlite3.Connection:
        """A fresh, seeded, isolated database for one trial of this task."""
        conn = db.create_database()
        self.seed(conn)
        return conn


TASKS: dict[str, Task] = {}


def register(task: Task) -> Task:
    if task.task_id in TASKS:
        raise ValueError(f"duplicate task id {task.task_id!r}")
    TASKS[task.task_id] = task
    return task


def tasks_for(split: Split | None = None) -> list[Task]:
    return [t for t in TASKS.values() if split is None or t.split == split]
