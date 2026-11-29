"""Command-line interface. Try: uv run finagentbench --help"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import asdict
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

import finagentbench.benchmark.tasks  # noqa: F401  (registers tasks)
from finagentbench.benchmark.task import TASKS, Task, tasks_for

app = typer.Typer(add_completion=False, no_args_is_help=True,
                  help="FinAgentBench: verifiable financial-operations environments for LLM agents.")
console = Console()


def _select(split: str, tasks: str | None) -> list[Task]:
    if tasks:
        ids = [t.strip() for t in tasks.split(",") if t.strip()]
        unknown = [i for i in ids if i not in TASKS]
        if unknown:
            raise typer.BadParameter(f"unknown task ids: {unknown}")
        return [TASKS[i] for i in ids]
    if split not in ("dev", "test", "all"):
        raise typer.BadParameter("split must be dev, test or all")
    return tasks_for(None if split == "all" else split)  # type: ignore[arg-type]


@app.command()
def oracle() -> None:
    """Run every task's reference solution through the full verifier (no API key needed)."""
    from finagentbench.environment import db
    from finagentbench.verification.verifier import verify

    table = Table("task", "split", "workflow", "difficulty", "full verifier")
    failures = 0
    for t in tasks_for():
        conn = t.build()
        before = db.clone_database(conn)
        t.oracle(conn)
        v = verify(t, before, conn, mode="full")
        failures += not v.passed
        table.add_row(t.task_id, t.split, t.workflow, t.difficulty,
                      "[green]pass" if v.passed else f"[red]FAIL {[c.name for c in v.failed]}")
    console.print(table)
    console.print(f"{len(tasks_for()) - failures}/{len(tasks_for())} oracle solutions pass")
    if failures:
        raise typer.Exit(1)


@app.command()
def mutations(out: Path = typer.Option(Path("results/mutations.json"),
                                       help="Where to save per-trial results.")) -> None:
    """Measure verifier quality with the mutation suite (no API key needed)."""
    from finagentbench.benchmark.mutations import run_suite

    results = run_suite(tasks_for())
    by_name: dict[str, list] = defaultdict(list)
    for r in results:
        by_name[r.mutation].append(r)

    table = Table("mutation", "class", "applied", "neutralized", "goal-only caught",
                  "full caught", "missed")
    for name, rs in by_name.items():
        eff = [r for r in rs if r.outcome != "neutralized"]
        table.add_row(name, rs[0].category, str(len(rs)), str(len(rs) - len(eff)),
                      str(sum(r.goal_only_caught for r in eff)),
                      str(sum(r.outcome == "caught" for r in eff)),
                      str(sum(r.outcome == "missed" for r in eff)))
    console.print(table)

    for category in ("trajectory", "environment_fault"):
        eff = [r for r in results if r.category == category and r.outcome != "neutralized"]
        if eff:
            g = sum(r.goal_only_caught for r in eff)
            f = sum(r.outcome == "caught" for r in eff)
            console.print(f"{category}: {len(eff)} effective | goal-only caught {g} "
                          f"({g / len(eff):.0%}) | full caught {f} ({f / len(eff):.0%})")

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps([asdict(r) for r in results], indent=1))
    console.print(f"saved {len(results)} results to {out}")
    if any(r.outcome == "missed" for r in results):
        raise typer.Exit(1)


@app.command()
def run(
    model: str = typer.Option("claude-haiku-5-5", help="Model ID with a price in PRICES."),
    config: str = typer.Option("A", help="Agent configuration (system prompt)."),
    split: str = typer.Option("dev", help="dev, test or all."),
    tasks: str | None = typer.Option(None, help="Comma-separated task IDs; overrides --split."),
    trials: int = typer.Option(1, min=1, help="Trials per task."),
    max_steps: int = typer.Option(25, min=1, help="Agent step cap per trial."),
    out: Path = typer.Option(Path("results/runs"), help="Root folder for run outputs."),
) -> None:
    """Run a real model on tasks and verify every trial (needs ANTHROPIC_API_KEY)."""
    from finagentbench.agents.loop import PROMPTS
    from finagentbench.agents.model_client import SPEND, AnthropicClient
    from finagentbench.benchmark.runner import run_many, start_run

    if config not in PROMPTS:
        raise typer.BadParameter(f"unknown config {config!r}; available: {sorted(PROMPTS)}")
    selected = _select(split, tasks)
    client = AnthropicClient(model)
    run_dir = start_run(out, model=model, config=config, split=split if not tasks else "custom",
                        trials=trials, max_steps=max_steps,
                        task_ids=[t.task_id for t in selected])
    console.print(f"run {run_dir.name}: {len(selected)} tasks x {trials} trials, "
                  f"spend cap ${SPEND.cap_usd:.2f}")

    def show(r: dict) -> None:
        if "error" in r:
            console.print(f"[yellow]ERROR[/] {r['task_id']} t{r['trial']}: {r['error']}")
            return
        mark = "[green]PASS[/]" if r["reward"] else "[red]FAIL[/]"
        failed = ", ".join(c["name"] for c in r["failed_checks"])
        console.print(f"{mark} {r['task_id']} t{r['trial']}  goal_only={r['goal_only_reward']}  "
                      f"steps={r['steps']}  ${r['cost_usd']:.4f}  {failed}")

    records = run_many(selected, client, config=config, trials=trials, max_steps=max_steps,
                       run_dir=run_dir, on_record=show)
    ok = [r for r in records if "error" not in r]
    if ok:
        full = sum(r["reward"] for r in ok) / len(ok)
        goal = sum(r["goal_only_reward"] for r in ok) / len(ok)
        console.print(f"\nfull verifier pass rate {full:.0%} | goal-only pass rate {goal:.0%} "
                      f"| {len(ok)} trials")
    console.print(f"spent ${SPEND.total.cost_usd:.4f} | results in {run_dir}")


@app.command()
def rescore(run_dir: Path = typer.Argument(..., help="A folder under results/runs/.")) -> None:
    """Re-verify a past run by replaying its recorded tool calls (no model calls)."""
    from finagentbench.benchmark.replay import replay_trace

    rows = [r for p in sorted((run_dir / "traces").glob("*.json"))
            if (r := replay_trace(p)) is not None]
    table = Table("task", "trial", "original", "rescored", "reason codes match",
                  "replay mismatches", "still failing")
    for r in rows:
        table.add_row(r["task_id"], str(r["trial"]), str(r["original_reward"]), str(r["reward"]),
                      str(r["reason_codes_match"]), str(r["replay_mismatches"]),
                      ", ".join(r["failed_checks"]))
    console.print(table)
    passed = sum(r["reward"] for r in rows)
    console.print(f"rescored pass rate {passed}/{len(rows)} | total replay mismatches "
                  f"{sum(r['replay_mismatches'] for r in rows)}")
    (run_dir / "rescored.json").write_text(json.dumps(rows, indent=1))


@app.command()
def report(
    runs: list[Path] = typer.Argument(..., help="Final run folders."),
    mutations_file: Path = typer.Option(Path("results/mutations.json")),
    judge_file: Path = typer.Option(Path("results/judge/judge_results.json")),
    out_dir: Path = typer.Option(Path("reports")),
) -> None:
    """Generate reports/results.md and charts from saved results (no API calls)."""
    from finagentbench.benchmark.report import build_report

    path = build_report(list(runs), mutations_file,
                        judge_file if judge_file.exists() else None, out_dir)
    console.print(f"wrote {path}")


@app.command()
def judge(
    runs: list[Path] = typer.Argument(None, help="Run folders whose real trials to judge."),
    model: str = typer.Option("claude-sonnet-5-5", help="Judge model."),
    workers: int = typer.Option(4, min=1, help="Parallel judge requests."),
    real_trials: int = typer.Option(1, min=0, help="Real trials judged per task per run."),
    resume: bool = typer.Option(False, help="Keep valid verdicts in --out; judge only the rest."),
    out: Path = typer.Option(Path("results/judge/judge_results.json")),
) -> None:
    """Compare a transcript-reading LLM judge with the state-based verifier."""
    from finagentbench.agents.model_client import SPEND, AnthropicClient
    from finagentbench.verification.judge import run_judge_experiment, summarize

    existing = json.loads(out.read_text()) if resume and out.exists() else None
    rows = run_judge_experiment(AnthropicClient(model), list(runs or []), workers=workers,
                                real_trials=real_trials, existing=existing)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rows, indent=1, default=str))
    for line in summarize(rows):
        console.print(line)
    console.print(f"saved {len(rows)} rows to {out} | spent ${SPEND.total.cost_usd:.4f}")

