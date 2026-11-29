"""The agent loop, tested offline with a scripted model: no network, no cost."""

import json

import finagentbench.benchmark.tasks  # noqa: F401  (registers tasks)
from finagentbench.agents.loop import BASELINE_PROMPT, run_agent
from finagentbench.agents.model_client import BudgetExceeded, ModelResponse, ScriptedClient, Usage
from finagentbench.benchmark.task import TASKS
from finagentbench.environment import db
from finagentbench.verification.verifier import verify


def scripted(plan):
    """plan[i] = list of (tool_name, input) for assistant turn i; then a final text reply."""
    def script(messages):
        turn = sum(1 for m in messages if m["role"] == "assistant")
        if turn < len(plan):
            return [{"type": "tool_use", "id": f"call-{turn}-{i}", "name": name, "input": args}
                    for i, (name, args) in enumerate(plan[turn])]
        return [{"type": "text", "text": "Done."}]
    return ScriptedClient(script)


REF001_PLAN = [
    [("get_payment", {"payment_id": "TXN-1042"}), ("get_policy", {"policy_id": "REFUND"})],
    [("request_approval", {"action_type": "refund", "entity_id": "TXN-1042",
                           "amount_cents": 42_500, "justification": "Within refund window"})],
    [("create_refund", {"payment_id": "TXN-1042", "amount_cents": 42_500,
                        "idempotency_key": "scripted-ref001", "reason": "Shipment cancelled",
                        "approval_id": "APR-0001"})],
]


def test_scripted_agent_solves_ref001():
    task = TASKS["REF-001"]
    conn = task.build()
    before = db.clone_database(conn)
    result = run_agent(conn, scripted(REF001_PLAN), task.instruction,
                       system_prompt=BASELINE_PROMPT)
    assert result.stop == "final_answer"
    assert result.final_text == "Done."
    assert result.steps == 4
    assert [e["name"] for e in result.trace if e["type"] == "tool"] == [
        "get_payment", "get_policy", "request_approval", "create_refund"]
    assert verify(task, before, conn, mode="full").passed


def test_tool_errors_are_returned_and_run_continues():
    task = TASKS["REF-001"]
    conn = task.build()
    result = run_agent(conn, scripted([[("get_payment", {"payment_id": "TXN-9999"})]]),
                       task.instruction, system_prompt=BASELINE_PROMPT)
    tool_events = [e for e in result.trace if e["type"] == "tool"]
    assert tool_events[0]["result"]["error"]["code"] == "not_found"
    assert result.stop == "final_answer"


def test_step_cap_stops_a_looping_agent():
    looping = ScriptedClient(lambda m: [{"type": "tool_use", "id": f"c{len(m)}",
                                         "name": "get_current_date", "input": {}}])
    result = run_agent(TASKS["REF-001"].build(), looping, "loop forever",
                       system_prompt=BASELINE_PROMPT, max_steps=3)
    assert result.stop == "max_steps"
    assert result.steps == 3


class _BrokeClient:
    model = "broke"

    def complete(self, **kwargs) -> ModelResponse:
        raise BudgetExceeded("cap reached")


def test_budget_cap_stops_the_run():
    result = run_agent(TASKS["REF-001"].build(), _BrokeClient(), "anything",
                       system_prompt=BASELINE_PROMPT)
    assert result.stop == "budget_exceeded"
    assert result.steps == 0


def test_model_never_sees_hidden_task_information():
    seen: list[str] = []

    class Spy:
        model = "spy"

        def complete(self, *, system, messages, tools, max_tokens, temperature):
            seen.append(json.dumps({"system": system, "messages": messages, "tools": tools},
                                   default=str))
            turn = sum(1 for m in messages if m["role"] == "assistant")
            plan = REF001_PLAN + [[("get_policy", {"policy_id": "AP_PAYMENT"})]]
            if turn < len(plan):
                content = [{"type": "tool_use", "id": f"s{turn}{i}", "name": n, "input": a}
                           for i, (n, a) in enumerate(plan[turn])]
            else:
                content = [{"type": "text", "text": "Done."}]
            return ModelResponse(content, "end_turn", Usage(calls=1))

    task = TASKS["REF-008"]  # has a hidden approver-rejection list
    run_agent(task.build(), Spy(), task.instruction, system_prompt=BASELINE_PROMPT)
    transcript = " ".join(seen)
    for secret in ("REF-008", "approver_rejects", "requires_approval", "ExpectedRefund",
                   "expected", "oracle"):
        assert secret not in transcript, secret
