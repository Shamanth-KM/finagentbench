"""Verifier quality is a tested property: the full verifier misses no mutation."""

import pytest

import finagentbench.benchmark.tasks  # noqa: F401  (registers tasks)
from finagentbench.benchmark.mutations import MUTATIONS, run_suite
from finagentbench.benchmark.task import tasks_for


@pytest.fixture(scope="module")
def results():
    return run_suite(tasks_for())


def test_full_verifier_misses_nothing(results):
    missed = [(r.task_id, r.mutation) for r in results if r.outcome == "missed"]
    assert missed == []


def test_goal_only_verifier_is_measurably_weaker(results):
    effective = [r for r in results if r.outcome != "neutralized"]
    assert any(not r.goal_only_caught for r in effective)


def test_every_mutation_applies_to_some_task(results):
    assert {r.mutation for r in results} == {m.name for m in MUTATIONS}
