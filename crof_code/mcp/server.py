"""High-level MCP client for a single server."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Optional

from crof_code.mcp.protocol import HttpTransport, MCPError, StdioTransport

PROTOCOL_VERSION = "2024-11-05"
CLIENT_INFO = {"name": "crof-code", "version": "0.1.0"}


@dataclass
class MCPServerConfig:
    name: str
    transport: str = "stdio"  # "stdio" or "http"
    # stdio
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: Optional[str] = None
    # http
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    # common
    timeout: float = 30.0
    disabled: bool = False


class MCPServer:
    """Wraps a transport with the MCP handshake and capability discovery."""

    def __init__(self, cfg: MCPServerConfig):
        self.cfg = cfg
        self.transport = None  # StdioTransport | HttpTransport | None
        self.server_info: dict = {}
        self.capabilities: dict = {}
        self.tools: list[dict] = []
        self.resources: list[dict] = []
        self.resource_templates: list[dict] = []
        self.prompts: list[dict] = []
        self.error: Optional[str] = None
        self.protocol_version: Optional[str] = None

    # ---------- lifecycle ----------

    def start(self) -> None:
        if self.cfg.transport == "http":
            self.transport = HttpTransport(self.cfg.url, self.cfg.headers, timeout=self.cfg.timeout)
        else:
            self.transport = StdioTransport(
                self.cfg.command, self.cfg.args, self.cfg.env, self.cfg.cwd
            )
        try:
            init_result = self.transport.request("initialize", {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"roots": {"listChanged": False}, "sampling": {}},
                "clientInfo": CLIENT_INFO,
            }, timeout=self.cfg.timeout)
        except MCPError:
            self.transport.close()
            self.transport = None
            raise
        self.server_info = init_result.get("serverInfo", {}) if isinstance(init_result, dict) else {}
        self.capabilities = init_result.get("capabilities", {}) if isinstance(init_result, dict) else {}
        self.protocol_version = init_result.get("protocolVersion") if isinstance(init_result, dict) else None
        self.transport.notify("notifications/initialized")
        self._refresh_lists()

    def _refresh_lists(self) -> None:
        if self.capabilities.get("tools") is not None:
            try:
                r = self.transport.request("tools/list", timeout=self.cfg.timeout)
                self.tools = r.get("tools", []) if isinstance(r, dict) else []
            except MCPError:
                self.tools = []
        if self.capabilities.get("resources") is not None:
            try:
                r = self.transport.request("resources/list", timeout=self.cfg.timeout)
                self.resources = r.get("resources", []) if isinstance(r, dict) else []
            except MCPError:
                self.resources = []
            try:
                r = self.transport.request("resources/templates/list", timeout=self.cfg.timeout)
                self.resource_templates = r.get("resourceTemplates", []) if isinstance(r, dict) else []
            except MCPError:
                self.resource_templates = []
        if self.capabilities.get("prompts") is not None:
            try:
                r = self.transport.request("prompts/list", timeout=self.cfg.timeout)
                self.prompts = r.get("prompts", []) if isinstance(r, dict) else []
            except MCPError:
                self.prompts = []

    def stop(self) -> None:
        if self.transport:
            self.transport.close()
            self.transport = None

    @property
    def running(self) -> bool:
        return self.transport is not None and self.transport.alive()

    # ---------- operations ----------

    def call_tool(self, name: str, arguments: dict) -> str:
        if not self.transport:
            return "error: server not running"
        try:
            result = self.transport.request(
                "tools/call",
                {"name": name, "arguments": arguments or {}},
                timeout=self.cfg.timeout,
            )
        except MCPError as e:
            return f"error: {e}"
        return _content_to_text(result, is_tool_result=True)

    def read_resource(self, uri: str) -> str:
        if not self.transport:
            return "error: server not running"
        try:
            result = self.transport.request("resources/read", {"uri": uri}, timeout=self.cfg.timeout)
        except MCPError as e:
            return f"error: {e}"
        contents = result.get("contents", []) if isinstance(result, dict) else []
        parts = []
        for c in contents:
            if not isinstance(c, dict):
                continue
            if "text" in c:
                parts.append(c["text"])
            elif "blob" in c:
                parts.append(f"[binary {c.get('mimeType', 'application/octet-stream')} {len(c['blob'])} chars b64]")
        return "\n".join(parts) or "(empty)"

    def get_prompt(self, name: str, arguments: Optional[dict] = None) -> dict:
        if not self.transport:
            return {"error": "server not running"}
        try:
            return self.transport.request(
                "prompts/get",
                {"name": name, "arguments": arguments or {}},
                timeout=self.cfg.timeout,
            )
        except MCPError as e:
            return {"error": str(e)}


def _content_to_text(result: dict, is_tool_result: bool = False) -> str:
    """Flatten MCP content blocks into a text payload suitable for tool_result."""
    if not isinstance(result, dict):
        return str(result)
    blocks = result.get("content", [])
    is_error = bool(result.get("isError"))
    parts: list[str] = []
    for b in blocks:
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        if t == "text":
            parts.append(b.get("text", ""))
        elif t == "image":
            mime = b.get("mimeType", "")
            parts.append(f"[image {mime}]")
        elif t == "resource":
            res = b.get("resource", {})
            if "text" in res:
                parts.append(res["text"])
            else:
                parts.append(f"[resource {res.get('uri','')}]")
        else:
            parts.append(json.dumps(b))
    out = "\n".join(p for p in parts if p) or "(no content)"
    if is_error and is_tool_result:
        out = "error: " + out
    return out
