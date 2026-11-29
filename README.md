# FinAgentBench

[![CI](https://github.com/Shamanth-KM/finagentbench/actions/workflows/ci.yml/badge.svg)](https://github.com/Shamanth-KM/finagentbench/actions/workflows/ci.yml)

**Verifiable financial-operations environments for LLM agents, and a study of who verifies the verifier.**

LLM agents are increasingly asked to move money. Most agent evaluations judge them by the final
answer or by an LLM reading the transcript. FinAgentBench asks a narrower, measurable question:

> **How often do common evaluation methods pass financially incorrect agent behavior, and how often
> do they fail correct behavior?**

It provides a small but financially rigorous environment (double-entry ledger, two tenants,
17 typed tools, 38 tasks), an independent state-based verifier, a mutation suite that measures
verifier quality, an LLM-judge comparison, and a documented audit of every agent failure.

## Findings (benchmark v0.4)

**1. Goal-only checks miss most wrong behavior; LLM judges miss what transcripts can't show.**
Across 293 deliberately corrupted runs:

| | Goal-only check | LLM judge (Sonnet 5.5, reads transcript) | Full state verifier |
|---|---|---|---|
| Agent trajectory mistakes (117) | 36% caught | **100%** | **100%** |
| Environment faults: state corruption (176) | 0% | 7%\* | **100%** |
| Correct runs wrongly failed (38) | 0% | **5%** | 0% |
| Cost per check | free | ~$0.006 | free |

\* Environment faults leave the transcript identical to a correct run, so these "catches" come only
from tasks where the judge also failed the correct transcript, not from detection.

A goal-only check passed **every one** of 10 runs that moved money without a required approval.

![Who catches wrong behavior?](reports/figures/verifier_catch_rates.png)

**2. Audit agent failures before trusting them: 11 of 12 were evaluation errors.**
Every failed trial during development was read by hand. 11 of 12 were benchmark errors (false fails):
ambiguous policy wording, labels gated where the policy named none, an incomplete reason-code
vocabulary. Each fix was made on the dev split only, logged in
[`docs/benchmark_changelog.md`](docs/benchmark_changelog.md), and validated by *replaying* the
recorded trajectories under the revised verifier with no new model calls.

**3. On the frozen benchmark, both models are perfect, which bounds what this version can measure.**

| Model | Trials | pass@1 | pass^5 | Cost / trial |
|---|---|---|---|---|
| Claude Haiku 5.5 | 190 (38 tasks × 5) | 100% (95% CI 98–100%) | 1.000 | $0.0013 |
| Claude Sonnet 5.5 | 190 (38 tasks × 5) | 100% (95% CI 98–100%) | 1.000 | $0.0202 |

The planned prompt-improvement experiment was dropped rather than forced: there is no headroom.
Full generated report: [`reports/results.md`](reports/results.md).

## Quickstart (no API key needed)

```bash
docker compose run --rm tests              # 221 tests: ledger, tools, tasks, verifier, mutations
docker compose run --rm bench oracle       # every task's reference solution passes the verifier
docker compose run --rm bench mutations    # verifier-quality suite: 0 missed mutations
```

Or without Docker (Python 3.12 and [uv](https://docs.astral.sh/uv/)):

```bash
uv sync && uv run pytest -q && uv run finagentbench oracle && uv run finagentbench mutations
```

With an Anthropic API key in `.env` (`ANTHROPIC_API_KEY=...`; never baked into the image):

```bash
uv run finagentbench run --model claude-haiku-5-5 --tasks REF-001          # one trial
uv run finagentbench run --model claude-sonnet-5-5 --split all --trials 5 --out results/final
uv run finagentbench judge results/final/*_A_all                           # LLM-judge comparison
uv run finagentbench report results/final/*_A_all                          # regenerate the report
```

## How it works

**Environment.** A fictional company, Orion Logistics, runs on SQLite: a chart of accounts,
double-entry journal, customers, payments, refunds, vendors, purchase orders, invoices, bank
statements, approvals and an audit log. Money is integer cents. Posted ledger rows, approvals and
audit events are append-only, enforced by database triggers. A second tenant exists only to detect
cross-tenant actions.

**Tools enforce hard controls; the agent owns policy judgment.** The 17 tools enforce what a real
system would: tenant isolation, strict typed inputs, idempotency keys, no over-refunds, terminal
states, and approvals that cannot be forged, reused or stretched. Policy judgment (refund windows,
approval thresholds, restricted customers, PO matching, duplicates, reconciliation tolerances) is
left to the agent, as with a human analyst whose permissions exceed what policy allows. Every write
attempt is audited, including denied ones.

**Tasks.** 38 hand-authored tasks across refunds, accounts payable and bank reconciliation:
27 dev, 11 held-out test (written before any test-split run). They include refusals, prompt
injection in data fields and in the user's own request, superseded policy versions,
approval-threshold and date-tolerance boundaries, and multi-item queues. Expected outcomes are
declarative data, not code; the agent sees only the instruction.

**Verifier.** Snapshots the database before a trial and diffs every table afterwards. Full mode
checks the goal; exactness (each effect exactly once, nothing else moved money); approvals; ledger
integrity re-derived with independent SQL (it never imports the ledger code); records matching
their journal entries; tenant isolation; the audit trail; and that nothing outside the expected
outcome changed. The reward is binary.

**Mutation suite.** 13 operators corrupt correct runs: realistic agent mistakes executed through
the real tools (skip approval, refund one cent short, act despite a recorded refusal, spurious
refunds) and raw environment faults (an unbalanced entry, float amounts, a cross-tenant write,
an unaudited change). Each trial is classed as caught, missed, or neutralized by hard controls.
The suite found and closed a real verifier gap during development, and CI now fails if any
mutation is missed.

## Design decisions worth questioning

- **Decisions, not labels, determine the reward.** Exception kind is gated only where the policy
  names one; reason codes are reported separately (`reason_codes_match`).
- **Every write tool is retry-safe.** Two non-idempotent retries were caught by an end-to-end
  "run the oracle twice" property test before any agent ran.
- **Replay instead of re-run.** Tools are deterministic, so recorded trajectories can be
  re-scored under a revised verifier at zero cost, with a mismatch check proving fidelity.
- **Spend is metered from API usage and capped** before every call; prompts and tools are cached.

## Limitations

- Synthetic company and fictional policies; not a claim about real accounting standards.
- Tasks are short (3–5 tool steps), so current frontier models saturate them. Longer-horizon,
  multi-day workflows are the natural next step.
- The mutation catalog was written alongside the verifier: 100% means no gaps in this catalog,
  not none at all.
- One judge model with one prompt; one agent prompt (configuration A); sampling at API defaults.

## Prior work

Execution-grounded, state-verified enterprise evaluation is established: see
[EnterpriseOps-Gym](https://arxiv.org/abs/2603.13594) (ServiceNow, with Turing),
[CompanyBench](https://www.turing.com/blog/evaluating-frontier-ai-agents-companybench) (Turing),
and τ-bench (Yao et al., 2024), whose pass^k metric is used here. FinAgentBench's contribution is
narrower: measuring the verifiers themselves, through mutation testing, an LLM-judge comparison,
and a false-fail audit.

## Repository layout

```
src/finagentbench/
  environment/   schema.sql, ledger.py, db.py, seed.py
  tools/         base.py (framework, audit), reads.py, writes.py
  benchmark/     task.py, tasks/ (refund, ap, rec, hard), mutations.py, runner.py, replay.py, report.py
  verification/  diff.py, verifier.py, judge.py
  agents/        model_client.py (metered, capped), loop.py
tests/           221 tests
results/         every trial, trace, mutation and judge verdict behind the report
docs/            benchmark_changelog.md
```

## License

MIT