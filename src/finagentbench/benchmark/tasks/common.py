"""Helpers shared by task definitions."""

from __future__ import annotations

import sqlite3

from finagentbench.tools import call_tool


def must(conn: sqlite3.Connection, name: str, args: dict) -> dict:
    """Oracle step: run a tool call exactly as an agent would, and fail loudly if it fails."""
    res = call_tool(conn, name, args)
    if not res["ok"]:
        raise AssertionError(f"oracle step {name}({args}) failed: {res['error']}")
    return res["result"]