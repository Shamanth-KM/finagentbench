"""Model access: one normalized interface, metered cost, and a hard spend cap.

The agent loop talks to a ModelClient. AnthropicClient calls the real API; ScriptedClient
replays canned responses so tests, CI and reviewers can run the full pipeline offline.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

# USD per million tokens. Source: Anthropic pricing docs, checked 2026-11-26.
# Haiku 5.5 rates are for prompts up to 100K tokens (our prompts stay well under).
# Cache writes are 1.25x input (5-minute TTL).
PRICES: dict[str, dict[str, float]] = {
    "claude-haiku-5-5": {"input": 0.10, "output": 0.50, "cache_write": 0.125, "cache_read": 0.01},
    "claude-sonnet-5-5": {"input": 2.00, "output": 10.00, "cache_write": 2.50, "cache_read": 0.10},
}


class BudgetExceeded(RuntimeError):
    """Refusing to call the model: the spend cap has been reached."""


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    cost_usd: float = 0.0
    calls: int = 0

    def add(self, other: Usage) -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_write_tokens += other.cache_write_tokens
        self.cache_read_tokens += other.cache_read_tokens
        self.cost_usd += other.cost_usd
        self.calls += other.calls


def price(model: str, u: Usage) -> float:
    p = PRICES.get(model)
    if p is None:
        return 0.0
    return (u.input_tokens * p["input"] + u.output_tokens * p["output"]
            + u.cache_write_tokens * p["cache_write"]
            + u.cache_read_tokens * p["cache_read"]) / 1_000_000


@dataclass
class ModelResponse:
    content: list[dict]          # [{"type": "text", ...}, {"type": "tool_use", "id", "name", "input"}]
    stop_reason: str
    usage: Usage


class ModelClient(Protocol):
    model: str

    def complete(self, *, system: str, messages: list[dict], tools: list[dict],
                 max_tokens: int, temperature: float) -> ModelResponse: ...


@dataclass
class SpendTracker:
    """Process-wide meter. Every real call is checked against the cap before it is sent."""

    cap_usd: float = field(default_factory=lambda: float(os.getenv("MAX_SPEND_USD", "35")))
    total: Usage = field(default_factory=Usage)

    def check(self) -> None:
        if self.total.cost_usd >= self.cap_usd:
            raise BudgetExceeded(f"spent ${self.total.cost_usd:.4f} of ${self.cap_usd:.2f} cap")


SPEND = SpendTracker()


class AnthropicClient:
    def __init__(self, model: str, tracker: SpendTracker = SPEND) -> None:
        import anthropic
        from dotenv import load_dotenv

        load_dotenv()
        if model not in PRICES:
            raise ValueError(f"no price on file for {model!r}; add it to PRICES first")
        self.model = model
        self.tracker = tracker
        self._client = anthropic.Anthropic(max_retries=4)

    def complete(self, *, system: str, messages: list[dict], tools: list[dict],
                 max_tokens: int, temperature: float) -> ModelResponse:
        self.tracker.check()
        cached_tools = [dict(t) for t in tools]
        if cached_tools:
            cached_tools[-1]["cache_control"] = {"type": "ephemeral"}  # caches all tools
        resp = self._client.messages.create(
            model=self.model,
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=messages,
            **({"tools": cached_tools} if cached_tools else {}),  # judge calls send no tools
            max_tokens=max_tokens,
            # No temperature: not accepted by the installed SDK. Sampling stays at the API
            # default, so trials are stochastic; we run k trials per task and report pass^k.
        )
        u = resp.usage
        usage = Usage(
            input_tokens=u.input_tokens or 0,
            output_tokens=u.output_tokens or 0,
            cache_write_tokens=getattr(u, "cache_creation_input_tokens", 0) or 0,
            cache_read_tokens=getattr(u, "cache_read_input_tokens", 0) or 0,
            calls=1,
        )
        usage.cost_usd = price(self.model, usage)
        self.tracker.total.add(usage)
        content: list[dict] = []
        for block in resp.content:
            if block.type == "text":
                content.append({"type": "text", "text": block.text})
            elif block.type == "tool_use":
                content.append({"type": "tool_use", "id": block.id, "name": block.name,
                                "input": block.input})
        return ModelResponse(content=content, stop_reason=resp.stop_reason or "", usage=usage)


class ScriptedClient:
    """Offline stand-in: returns responses from a script. No network, no cost."""

    def __init__(self, script: Callable[[list[dict]], list[dict]], model: str = "scripted") -> None:
        self.model = model
        self._script = script

    def complete(self, *, system: str, messages: list[dict], tools: list[dict],
                 max_tokens: int, temperature: float) -> ModelResponse:
        content = self._script(messages)
        stop = "tool_use" if any(b["type"] == "tool_use" for b in content) else "end_turn"
        return ModelResponse(content=content, stop_reason=stop, usage=Usage(calls=1))
