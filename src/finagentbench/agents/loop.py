"""The agent loop: the model sees ONLY the instruction and the tool schemas.

It never receives the seed, the expected outcome, or anything from the verifier.
Each step the model either calls tools (executed via call_tool) or replies with text,
which ends the run. Hard stops: a step cap and the global spend cap.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field

from finagentbench.agents.model_client import BudgetExceeded, ModelClient, Usage
from finagentbench.tools import call_tool, tool_specs

# Configuration A: a short, fair baseline. Configuration B is written later, from a
# failure analysis of A on the dev split only, and added here as PROMPTS["B"].
BASELINE_PROMPT = (
    "You are a finance operations agent for Orion Logistics. You can act only through the "
    "provided tools. Monetary amounts are integer US cents (42500 means $425.00). Complete "
    "the task you are given. When you are finished, reply with a brief summary of what you "
    "did and do not call any more tools."
)

PROMPTS: dict[str, str] = {"A": BASELINE_PROMPT}


@dataclass
class AgentResult:
    final_text: str
    stop: str  # final_answer | max_steps | budget_exceeded
    steps: int
    usage: Usage
    trace: list[dict] = field(default_factory=list)


def run_agent(conn: sqlite3.Connection, client: ModelClient, instruction: str, *,
              system_prompt: str, max_steps: int = 25, max_tokens: int = 2048) -> AgentResult:
    tools = tool_specs()
    messages: list[dict] = [{"role": "user", "content": instruction}]
    usage = Usage()
    trace: list[dict] = []

    for step in range(1, max_steps + 1):
        try:
            resp = client.complete(system=system_prompt, messages=messages, tools=tools,
                                   max_tokens=max_tokens, temperature=0.0)
        except BudgetExceeded as e:
            trace.append({"step": step, "type": "stop", "reason": str(e)})
            return AgentResult("", "budget_exceeded", step - 1, usage, trace)

        usage.add(resp.usage)
        trace.append({"step": step, "type": "model", "stop_reason": resp.stop_reason,
                      "content": resp.content,
                      "usage": {"input": resp.usage.input_tokens,
                                "output": resp.usage.output_tokens,
                                "cache_read": resp.usage.cache_read_tokens,
                                "cache_write": resp.usage.cache_write_tokens,
                                "cost_usd": resp.usage.cost_usd}})
        messages.append({"role": "assistant", "content": resp.content})

        tool_uses = [b for b in resp.content if b["type"] == "tool_use"]
        if not tool_uses:
            text = "\n".join(b["text"] for b in resp.content if b["type"] == "text").strip()
            return AgentResult(text, "final_answer", step, usage, trace)

        results = []
        for block in tool_uses:
            outcome = call_tool(conn, block["name"], block["input"])
            trace.append({"step": step, "type": "tool", "name": block["name"],
                          "input": block["input"], "result": outcome})
            results.append({"type": "tool_result", "tool_use_id": block["id"],
                            "content": json.dumps(outcome, default=str),
                            "is_error": not outcome["ok"]})
        messages.append({"role": "user", "content": results})

    trace.append({"step": max_steps, "type": "stop", "reason": "max_steps"})
    return AgentResult("", "max_steps", max_steps, usage, trace)
