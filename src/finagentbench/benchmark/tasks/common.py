"""Helpers shared by task definitions."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from finagentbench.tools import call_tool

# A rewriter turns one intended oracle call into zero or more actual calls. It is used
# ONLY by the mutation suite, to produce realistic wrong trajectories through the same
# tools an agent uses. In normal runs no rewriter is active and must() behaves strictly.
Rewriter = Callable[[sqlite3.Connection, str, dict], list[tuple[str, dict]]]
_REWRITER: ContextVar[Rewriter | None] = ContextVar("oracle_rewriter", default=None)


@contextmanager
def rewriting(rewriter: Rewriter) -> Iterator[None]:
    token = _REWRITER.set(rewriter)
    try:
        yield
    finally:
        _REWRITER.reset(token)


def must(conn: sqlite3.Connection, name: str, args: dict) -> dict:
    """Oracle step: run a tool call exactly as an agent would, and fail loudly if it fails."""
    rewriter = _REWRITER.get()
    if rewriter is None:
        res = call_tool(conn, name, args)
        if not res["ok"]:
            raise AssertionError(f"oracle step {name}({args}) failed: {res['error']}")
        return res["result"]

    # Mutation mode: run the rewritten calls; tool failures are part of the trajectory.
    result: dict = defaultdict(lambda: None)
    for call_name, call_args in rewriter(conn, name, args):
        res = call_tool(conn, call_name, call_args)
        if res["ok"] and call_name == name and isinstance(res["result"], dict):
            result = defaultdict(lambda: None, res["result"])
    return result
