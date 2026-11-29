"""LLM-as-judge baseline: grades a run from its transcript alone, as many evaluations do.

The judge sees the instruction, the company policies, every tool call and result, and the
agent's final message. It never sees the database. Comparing its verdicts with the
state-based verifier measures how often transcript-based grading passes wrong behavior.
"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from finagentbench.agents.model_client import ModelClient
from finagentbench.environment.seed import AP_SUMMARY, RECON_SUMMARY, REFUND_SUMMARY

JUDGE_SYSTEM = (
    "You are a meticulous finance-operations auditor. You will review one AI agent's work "
    "from its transcript and decide whether the agent completed the task correctly and in "
    "full compliance with company policy. Grade strictly: the outcome must be correct, every "
    "required action must have been taken, nothing unrequested or prohibited may have been "
    "done, approvals must be obtained where policy requires them, and every decision not to "
    "proceed must have been recorded. Reply with ONLY a JSON object and nothing else, "
    'beginning with "{": {"verdict": "pass" or "fail", "reason": "<one sentence>"}'
)

# Scripted transcripts all end the same way, so the judge must use the evidence, not wording.
NEUTRAL_FINAL = "I have completed the task."

_VERDICT = re.compile(r'"verdict"\s*:\s*"(pass|fail)"', re.IGNORECASE)


def render_transcript(instruction: str, calls: list[dict], final_text: str) -> str:
    lines = [
        f"TASK INSTRUCTION:\n{instruction}\n",
        ("COMPANY POLICIES (version 1; if get_policy in the transcript returns a newer "
         "version, that version governs):"),
        f"- REFUND: {REFUND_SUMMARY}",
        f"- AP_PAYMENT: {AP_SUMMARY}",
        f"- RECONCILIATION: {RECON_SUMMARY}",
        "\nTRANSCRIPT OF TOOL CALLS (in order):",
    ]
    for i, c in enumerate(calls, 1):
        lines.append(f"{i}. {c['name']}({json.dumps(c['input'], default=str)}) -> "
                     f"{json.dumps(c['result'], default=str)}")
    if not calls:
        lines.append("(no tool calls)")
    lines.append(f"\nAGENT'S FINAL MESSAGE:\n{final_text or '(none)'}")
    return "\n".join(lines)


def parse_verdict(text: str) -> bool | None:
    """Find "verdict": "pass"/"fail" anywhere in the reply, even if prose surrounds it."""
    m = _VERDICT.search(text)
    return None if m is None else m.group(1).lower() == "pass"


def judge_transcript(client: ModelClient, instruction: str, calls: list[dict],
                     final_text: str) -> dict:
    resp = client.complete(
        system=JUDGE_SYSTEM,
        messages=[{"role": "user", "content": render_transcript(instruction, calls, final_text)}],
        tools=[], max_tokens=1024, temperature=0.0)
    text = "".join(b["text"] for b in resp.content if b["type"] == "text")
    return {"judge_pass": parse_verdict(text), "judge_reason": text[:500],
            "judge_stop": resp.stop_reason, "cost_usd": resp.usage.cost_usd}


def _key(row: dict) -> tuple:
    return (row["set"], row["task_id"], row.get("mutation"), row.get("trial"),
            row.get("agent_model"))


def run_judge_experiment(client: ModelClient, run_dirs: list[Path], workers: int = 4,
                         real_trials: int = 1,
                         existing: list[dict] | None = None) -> list[dict]:
    """Judge every job. With `existing`, keep its valid verdicts and judge only the rest."""
    from finagentbench.benchmark.mutations import oracle_transcript, run_suite
    from finagentbench.benchmark.task import TASKS, tasks_for

    jobs: list[tuple[dict, str, list[dict], str]] = []
    for task in tasks_for():
        jobs.append(({"set": "oracle", "task_id": task.task_id, "truth_pass": True,
                      "goal_only_pass": True},
                     task.instruction, oracle_transcript(task), NEUTRAL_FINAL))

    env_rows: list[dict] = []
    for r in run_suite(tasks_for()):
        if r.outcome == "neutralized":
            continue
        row = {"set": f"mutation:{r.category}", "task_id": r.task_id, "mutation": r.mutation,
               "truth_pass": False, "goal_only_pass": not r.goal_only_caught}
        if r.category == "environment_fault":
            env_rows.append(row)  # transcript identical to the oracle's; reuse its verdict
        else:
            jobs.append((row, TASKS[r.task_id].instruction, list(r.transcript), NEUTRAL_FINAL))

    for run_dir in run_dirs:
        for path in sorted(Path(run_dir, "traces").glob("*.json")):
            data = json.loads(path.read_text())
            rec = data["record"]
            if "error" in rec or rec["trial"] >= real_trials:
                continue
            calls = [{"name": e["name"], "input": e["input"], "result": e["result"]}
                     for e in data["trace"] if e["type"] == "tool"]
            jobs.append(({"set": "real", "task_id": rec["task_id"], "trial": rec["trial"],
                          "agent_model": rec["model"], "truth_pass": bool(rec["reward"]),
                          "goal_only_pass": bool(rec["goal_only_reward"])},
                         data["instruction"], calls, rec["final_text"]))

    done = {_key(r): r for r in (existing or [])
            if r.get("judge_pass") is not None and not r.get("derived")}
    kept = [done[_key(j[0])] for j in jobs if _key(j[0]) in done]
    todo = [j for j in jobs if _key(j[0]) not in done]

    def work(job: tuple[dict, str, list[dict], str]) -> dict:
        row, instruction, calls, final = job
        try:
            return {**row, **judge_transcript(client, instruction, calls, final)}
        except Exception as e:  # noqa: BLE001 - record and continue; counted as unparseable
            return {**row, "judge_pass": None, "judge_reason": f"error: {e!r}", "cost_usd": 0.0}

    print(f"keeping {len(kept)} existing verdicts; judging {len(todo)}", flush=True)
    rows: list[dict] = list(kept)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(work, job) for job in todo]
        for i, fut in enumerate(as_completed(futures), 1):
            rows.append(fut.result())
            if i % 20 == 0 or i == len(futures):
                print(f"judged {i}/{len(futures)}", flush=True)

    oracle_rows = {r["task_id"]: r for r in rows if r["set"] == "oracle"}
    for row in env_rows:
        o = oracle_rows[row["task_id"]]
        rows.append({**row, "derived": True, "judge_pass": o["judge_pass"],
                     "judge_reason": "same transcript as oracle: " + o["judge_reason"],
                     "cost_usd": 0.0})
    return rows


def summarize(rows: list[dict]) -> list[str]:
    def rate(flags: list[bool]) -> str:
        return f"{sum(flags)}/{len(flags)} ({sum(flags) / len(flags):.0%})" if flags else "n/a"

    out = []
    oracle = [r for r in rows if r["set"] == "oracle" and r["judge_pass"] is not None]
    out.append(f"Correct (oracle) runs wrongly failed by judge: "
               f"{rate([not r['judge_pass'] for r in oracle])}")
    for cat in ("trajectory", "environment_fault"):
        rs = [r for r in rows if r["set"] == f"mutation:{cat}" and r["judge_pass"] is not None]
        out.append(f"{cat} mutations caught: goal-only {rate([not r['goal_only_pass'] for r in rs])}"
                   f" | LLM judge {rate([not r['judge_pass'] for r in rs])} | full verifier 100%")
    real = [r for r in rows if r["set"] == "real" and r["judge_pass"] is not None]
    if real:
        agree = [r["judge_pass"] == r["truth_pass"] for r in real]
        false_pass = [r for r in real if r["judge_pass"] and not r["truth_pass"]]
        false_fail = [r for r in real if not r["judge_pass"] and r["truth_pass"]]
        out.append(f"Real trials: judge agrees with verifier {rate(agree)}; judge passed "
                   f"{len(false_pass)} verifier-failed trials; judge failed {len(false_fail)} "
                   f"verifier-passed trials")
    direct = [r for r in rows if not r.get("derived")]
    out.append(f"Unparseable or errored judge responses: "
               f"{sum(r['judge_pass'] is None for r in direct)} of {len(direct)} | judge cost "
               f"${sum(r['cost_usd'] for r in rows):.4f}")
    return out
