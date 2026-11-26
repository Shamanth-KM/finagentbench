"""Trial runner: build -> snapshot -> agent -> verify (both modes) -> save everything.

Each run directory is self-describing:
  config.json   model, config, prompt hash, git commit, sampling, step cap
  trials.jsonl  one record per trial (written as it finishes; crash-safe)
  traces/       full agent transcripts, for failure analysis and the LLM judge
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from finagentbench.agents.loop import PROMPTS, run_agent
from finagentbench.agents.model_client import SPEND, ModelClient
from finagentbench.benchmark.task import Task
from finagentbench.environment import db
from finagentbench.verification.verifier import verify


def _git(*args: str) -> str:
    try:
        return subprocess.run(["git", *args], capture_output=True, text=True,
                              check=True).stdout.strip()
    except Exception:  # noqa: BLE001
        return "unknown"


def start_run(out_root: Path | str, *, model: str, config: str, split: str, trials: int,
              max_steps: int, task_ids: list[str]) -> Path:
    prompt = PROMPTS[config]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = Path(out_root) / f"{stamp}_{model}_{config}_{split}"
    (run_dir / "traces").mkdir(parents=True)
    cfg = {
        "run_id": run_dir.name,
        "started_utc": stamp,
        "model": model,
        "config": config,
        "system_prompt": prompt,
        "system_prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest()[:16],
        "split": split,
        "task_ids": task_ids,
        "trials_per_task": trials,
        "max_steps": max_steps,
        "sampling": "API default (no temperature parameter); trials are stochastic",
        "git_commit": _git("rev-parse", "--short", "HEAD"),
        "git_dirty": _git("status", "--porcelain") != "",
        "spend_cap_usd": SPEND.cap_usd,
    }
    (run_dir / "config.json").write_text(json.dumps(cfg, indent=2))
    return run_dir


def run_trial(task: Task, client: ModelClient, *, config: str, trial: int,
              max_steps: int) -> tuple[dict, list[dict]]:
    conn = task.build()
    before = db.clone_database(conn)
    t0 = time.monotonic()
    result = run_agent(conn, client, task.instruction, system_prompt=PROMPTS[config],
                       max_steps=max_steps)
    latency = time.monotonic() - t0
    full = verify(task, before, conn, mode="full")
    goal = verify(task, before, conn, mode="goal_only")

    tool_events = [e for e in result.trace if e["type"] == "tool"]
    errors = [e["result"]["error"]["code"] for e in tool_events if not e["result"]["ok"]]
    record = {
        "task_id": task.task_id,
        "split": task.split,
        "workflow": task.workflow,
        "difficulty": task.difficulty,
        "authoring": task.authoring,
        "tags": list(task.tags),
        "trial": trial,
        "model": client.model,
        "config": config,
        "reward": full.reward,
        "goal_only_reward": goal.reward,
        "partial_score": round(full.partial_score, 4),
        "failed_checks": [{"name": c.name, "category": c.category, "detail": c.detail}
                          for c in full.failed],
        "stop": result.stop,
        "steps": result.steps,
        "tool_calls": len(tool_events),
        "tool_errors": len(errors),
        "invalid_tool_calls": sum(code in ("invalid_arguments", "unknown_tool")
                                  for code in errors),
        "denied_attempts": full.diagnostics["denied_attempts"],
        "reason_codes_match": full.diagnostics["reason_codes_match"],
        "input_tokens": result.usage.input_tokens,
        "output_tokens": result.usage.output_tokens,
        "cache_read_tokens": result.usage.cache_read_tokens,
        "cache_write_tokens": result.usage.cache_write_tokens,
        "cost_usd": round(result.usage.cost_usd, 6),
        "latency_s": round(latency, 2),
        "final_text": result.final_text,
    }
    return record, result.trace


def run_many(tasks: list[Task], client: ModelClient, *, config: str, trials: int,
             max_steps: int, run_dir: Path,
             on_record: Callable[[dict], None] | None = None) -> list[dict]:
    records: list[dict] = []
    with (run_dir / "trials.jsonl").open("a") as out:
        for task in tasks:
            for k in range(trials):
                try:
                    record, trace = run_trial(task, client, config=config, trial=k,
                                              max_steps=max_steps)
                except Exception as e:  # noqa: BLE001 - infra failure, not an agent failure
                    record, trace = {"task_id": task.task_id, "trial": k, "config": config,
                                     "model": client.model, "error": repr(e)}, []
                out.write(json.dumps(record) + "\n")
                out.flush()
                (run_dir / "traces" / f"{task.task_id}_t{k}.json").write_text(json.dumps(
                    {"instruction": task.instruction, "record": record, "trace": trace},
                    indent=1, default=str))
                records.append(record)
                if on_record:
                    on_record(record)
                if record.get("stop") == "budget_exceeded":
                    return records
    return records