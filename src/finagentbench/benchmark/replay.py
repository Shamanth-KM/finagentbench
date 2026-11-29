"""Replay recorded trajectories against a fresh build of their task, then verify.

Tools are deterministic, so re-executing a trace's logged tool calls reproduces the
original final state exactly. That lets a revised verifier re-score past trials with
no new model calls. Any tool result that differs from the recorded one is counted;
a faithful replay reports zero mismatches.
"""

from __future__ import annotations

import json
from pathlib import Path

from finagentbench.benchmark.task import TASKS
from finagentbench.environment import db
from finagentbench.tools import call_tool
from finagentbench.verification.verifier import verify


def replay_trace(path: Path | str) -> dict | None:
    data = json.loads(Path(path).read_text())
    record = data["record"]
    if "error" in record:
        return None
    task = TASKS[record["task_id"]]
    conn = task.build()
    before = db.clone_database(conn)
    mismatches = 0
    for event in data["trace"]:
        if event["type"] == "tool":
            outcome = call_tool(conn, event["name"], event["input"])
            mismatches += outcome != event["result"]
    full = verify(task, before, conn, mode="full")
    goal = verify(task, before, conn, mode="goal_only")
    return {
        "task_id": record["task_id"],
        "trial": record["trial"],
        "original_reward": record.get("reward"),
        "reward": full.reward,
        "goal_only_reward": goal.reward,
        "failed_checks": [c.name for c in full.failed],
        "reason_codes_match": full.diagnostics["reason_codes_match"],
        "replay_mismatches": mismatches,
    }
