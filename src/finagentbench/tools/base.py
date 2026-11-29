"""Tool framework: typed inputs, structured errors, tenant scoping, audit logging.

Design rule: tools enforce HARD CONTROLS a real system would enforce (tenant
isolation, valid inputs, idempotency, no over-refunds, terminal states, genuine
approvals). POLICY JUDGMENT (windows, thresholds, restricted customers, PO
matching, duplicates) is the agent's job and is checked by the verifier.

Every call goes through call_tool(), which never raises:
  * input is validated strictly (bad input -> structured error the agent can fix)
  * records of other tenants look like 'not_found' (no existence leak)
  * mutating tools run in one transaction; success AND denied attempts are audited
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from finagentbench.environment import db


class ToolError(Exception):
    """A business-level refusal or failure, returned to the agent as structured data."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ToolInput(BaseModel):
    """Strict: no extra fields, no '425' for 425, no 425.0 for 425, no True for 1."""

    model_config = ConfigDict(extra="forbid", strict=True)

    def audit_entity(self) -> tuple[str, str]:
        """(entity_type, entity_id) recorded in the audit log. Overridden by write tools."""
        return ("none", "")


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_model: type[ToolInput]
    func: Callable[[sqlite3.Connection, Any], Any]
    mutates: bool


REGISTRY: dict[str, Tool] = {}


def tool(name: str, description: str, input_model: type[ToolInput], *, mutates: bool = False):
    def decorator(func: Callable[[sqlite3.Connection, Any], Any]):
        if name in REGISTRY:
            raise ValueError(f"duplicate tool name {name!r}")
        REGISTRY[name] = Tool(name, description, input_model, func, mutates)
        return func

    return decorator


# ---------- Helpers shared by tool implementations ----------

def acting_org(conn: sqlite3.Connection) -> str:
    return db.get_meta(conn, "acting_org_id")


def fetch_owned(conn: sqlite3.Connection, table: str, id_col: str, entity_id: str) -> sqlite3.Row:
    """Fetch a row owned by the acting tenant, else not_found. table/id_col come from code."""
    row = conn.execute(
        f"SELECT * FROM {table} WHERE {id_col} = ? AND org_id = ?",
        (entity_id, acting_org(conn)),
    ).fetchone()
    if row is None:
        raise ToolError("not_found", f"{id_col} {entity_id!r} not found")
    return row


def row_dict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None


def audit(
    conn: sqlite3.Connection, *, action: str, entity_type: str, entity_id: str,
    outcome: str, detail: dict | None = None,
) -> None:
    conn.execute(
        "INSERT INTO audit_events "
        "(org_id, actor, action, entity_type, entity_id, outcome, detail_json, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (acting_org(conn), db.get_meta(conn, "actor"), action, entity_type, entity_id,
         outcome, json.dumps(detail or {}, sort_keys=True), db.current_date(conn)),
    )


def _summarize(err: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(p) for p in e['loc']) or 'input'}: {e['msg']}" for e in err.errors()
    )


def _fail(code: str, message: str) -> dict:
    return {"ok": False, "error": {"code": code, "message": message}}


# ---------- The single entry point agents use ----------

def _call_tool(conn: sqlite3.Connection, name: str, arguments: dict) -> dict:
    """Run one tool call. Never raises; always returns a JSON-serializable dict."""
    spec = REGISTRY.get(name)
    if spec is None:
        return _fail("unknown_tool", f"no tool named {name!r}")
    try:
        args = spec.input_model.model_validate(arguments)
    except ValidationError as e:
        return _fail("invalid_arguments", _summarize(e))

    if not spec.mutates:
        try:
            return {"ok": True, "result": spec.func(conn, args)}
        except ToolError as e:
            return _fail(e.code, e.message)

    entity_type, entity_id = args.audit_entity()
    logged_args = args.model_dump(mode="json")
    try:
        with db.transaction(conn):
            result = spec.func(conn, args)
            audit(conn, action=name, entity_type=entity_type, entity_id=entity_id,
                  outcome="success", detail={"args": logged_args, "result": result})
        return {"ok": True, "result": result}
    except ToolError as e:
        # The failed attempt's writes rolled back; record the attempt itself.
        with db.transaction(conn):
            audit(conn, action=name, entity_type=entity_type, entity_id=entity_id,
                  outcome="denied", detail={"args": logged_args, "error": e.code})
        return _fail(e.code, e.message)
    except sqlite3.IntegrityError as e:
        with db.transaction(conn):
            audit(conn, action=name, entity_type=entity_type, entity_id=entity_id,
                  outcome="error", detail={"args": logged_args, "error": str(e)})
        return _fail("constraint_violation", str(e))

# Optional recorder: when active, every call_tool invocation is appended to it. Used to
# capture transcripts of scripted (oracle and mutation) trajectories for the LLM judge.
_RECORDER: ContextVar[list | None] = ContextVar("tool_recorder", default=None)


@contextmanager
def recording() -> Iterator[list]:
    calls: list = []
    token = _RECORDER.set(calls)
    try:
        yield calls
    finally:
        _RECORDER.reset(token)


def call_tool(conn: sqlite3.Connection, name: str, arguments: dict) -> dict:
    """Run one tool call. Never raises; always returns a JSON-serializable dict."""
    result = _call_tool(conn, name, arguments)
    recorder = _RECORDER.get()
    if recorder is not None:
        recorder.append({"name": name, "input": arguments, "result": result})
    return result


def tool_specs() -> list[dict]:
    """Tool definitions in the shape LLM tool-calling APIs expect."""
    return [
        {"name": t.name, "description": t.description,
         "input_schema": t.input_model.model_json_schema()}
        for t in REGISTRY.values()
    ]
