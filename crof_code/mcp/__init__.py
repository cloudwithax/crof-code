"""MCP (Model Context Protocol) client integration."""

from crof_code.mcp.manager import MCPManager, MCP_CONFIG_PATH
from crof_code.mcp.protocol import MCPError
from crof_code.mcp.server import MCPServer, MCPServerConfig

__all__ = ["MCPManager", "MCPServer", "MCPServerConfig", "MCPError", "MCP_CONFIG_PATH"]
