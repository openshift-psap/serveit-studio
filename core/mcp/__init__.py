"""MCP package — credentials, supervisor, and hosted servers for ServeIt Studio."""

from .credentials import api_allowed, issue_mcp_credential, mcp_tool_allowed, verify_mcp_credential  # noqa: F401
from .supervisor import ensure_mcp_runtime, start_mcp_supervisor  # noqa: F401

__all__ = ["api_allowed", "issue_mcp_credential", "mcp_tool_allowed", "verify_mcp_credential", "ensure_mcp_runtime", "start_mcp_supervisor"]
