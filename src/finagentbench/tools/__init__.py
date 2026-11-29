"""Agent-facing tools. Importing this package registers every tool."""

from finagentbench.tools import reads, writes  # noqa: F401  (registers tools on import)
from finagentbench.tools.base import REGISTRY, ToolError, call_tool, tool_specs

__all__ = ["REGISTRY", "ToolError", "call_tool", "tool_specs"]
