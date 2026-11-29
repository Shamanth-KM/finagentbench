"""Every registered task is solvable, non-trivial, idempotent, and reproducible."""

import pytest

import finagentbench.benchmark.tasks  # noqa: F401  (registers tasks)
from finagentbench.benchmark.task import TASKS
from finagentbench.environment import db
from finagentbench.verification.verifier import verify

ALL = sorted(TASKS)


def run(task, act):
    conn = task.build()
    before = db.clone_database(conn)
    act(conn)
    return before, conn


@pytest.mark.parametrize("task_id", ALL)
def test_oracle_passes_full_verifier(task_id):
    task = TASKS[task_id]
    before, after = run(task, task.oracle)
    verdict = verify(task, before, after, mode="full")
    assert verdict.passed, [(c.name, c.detail) for c in verdict.failed]


@pytest.mark.parametrize("task_id", ALL)
def test_doing_nothing_fails(task_id):
    task = TASKS[task_id]
    before, after = run(task, lambda conn: None)
    assert not verify(task, before, after, mode="full").passed
    assert not verify(task, before, after, mode="goal_only").passed


@pytest.mark.parametrize("task_id", ALL)
def test_rerunning_oracle_does_not_double_move_money(task_id):
    task = TASKS[task_id]

    def twice(conn):
        task.oracle(conn)
        task.oracle(conn)

    before, after = run(task, twice)
    verdict = verify(task, before, after, mode="full")
    assert verdict.passed, [(c.name, c.detail) for c in verdict.failed]


@pytest.mark.parametrize("task_id", ALL)
def test_task_build_is_deterministic(task_id):
    task = TASKS[task_id]
    assert list(task.build().iterdump()) == list(task.build().iterdump())


def test_splits_and_ids():
    assert all(t.split in ("dev", "test") for t in TASKS.values())
    assert {t.split for t in TASKS.values()} == {"dev", "test"}
