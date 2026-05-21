"""Manage multiple MCP servers: load config, start in parallel, expose tools."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Optional

from crof_code.config import CONFIG_DIR
from crof_code.mcp.server import MCPServer, MCPServerConfig

MCP_CONFIG_PATH = CONFIG_DIR / "mcp.json"


def load_config(path: Optional[Path] = None) -> tuple[list[MCPServerConfig], list[str]]:
    """Return (configs, parse_errors)."""
    p = path or MCP_CONFIG_PATH
    if not p.exists():
        return [], []
    try:
        data = json.loads(p.read_text())
    except json.JSONDecodeError as e:
        return [], [f"invalid JSON in {p}: {e}"]
    configs: list[MCPServerConfig] = []
    errors: list[str] = []
    servers = data.get("mcpServers") or {}
    if not isinstance(servers, dict):
        return [], [f"'mcpServers' must be an object in {p}"]
    for name, conf in servers.items():
        if not isinstance(conf, dict):
            errors.append(f"{name}: config must be an object")
            continue
        # auto-detect transport: 'url' => http, 'command' => stdio
        transport = conf.get("transport") or ("http" if conf.get("url") else "stdio")
        cfg = MCPServerConfig(
            name=name,
            transport=transport,
            command=conf.get("command", ""),
            args=list(conf.get("args") or []),
            env={k: str(v) for k, v in (conf.get("env") or {}).items()},
            cwd=conf.get("cwd"),
            url=conf.get("url", ""),
            headers={k: str(v) for k, v in (conf.get("headers") or {}).items()},
            timeout=float(conf.get("timeout", 30)),
            disabled=bool(conf.get("disabled", False)),
        )
        configs.append(cfg)
    return configs, errors


def write_server_entry(name: str, entry: dict, path: Optional[Path] = None) -> Path:
    """Add or replace one server entry in mcp.json, preserving the rest."""
    p = path or MCP_CONFIG_PATH
    data: dict = {"mcpServers": {}}
    if p.exists():
        try:
            existing = json.loads(p.read_text())
            if isinstance(existing, dict):
                data = existing
                data.setdefault("mcpServers", {})
        except json.JSONDecodeError:
            pass
    data["mcpServers"][name] = entry
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2))
    return p


def remove_server_entry(name: str, path: Optional[Path] = None) -> bool:
    p = path or MCP_CONFIG_PATH
    if not p.exists():
        return False
    try:
        data = json.loads(p.read_text())
    except json.JSONDecodeError:
        return False
    servers = data.get("mcpServers") or {}
    if name not in servers:
        return False
    del servers[name]
    p.write_text(json.dumps(data, indent=2))
    return True


class MCPManager:
    def __init__(self, config_path: Optional[Path] = None):
        self.config_path = config_path or MCP_CONFIG_PATH
        self.servers: dict[str, MCPServer] = {}
        self.config_errors: list[str] = []

    # ---------- lifecycle ----------

    def start_all(self, parallel: bool = True) -> None:
        configs, errors = load_config(self.config_path)
        self.config_errors = list(errors)

        def _start_one(cfg: MCPServerConfig) -> None:
            srv = MCPServer(cfg)
            if cfg.disabled:
                srv.error = "disabled"
                self.servers[cfg.name] = srv
                return
            try:
                srv.start()
            except Exception as e:
                srv.error = str(e)
            self.servers[cfg.name] = srv

        if parallel and len(configs) > 1:
            threads = [threading.Thread(target=_start_one, args=(c,), daemon=True) for c in configs]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        else:
            for c in configs:
                _start_one(c)

    def stop_all(self) -> None:
        for srv in list(self.servers.values()):
            try:
                srv.stop()
            except Exception:
                pass

    def reload(self) -> None:
        self.stop_all()
        self.servers.clear()
        self.start_all()

    # ---------- inspection ----------

    @property
    def active_servers(self) -> list[MCPServer]:
        return [s for s in self.servers.values() if s.running]

    def summary(self) -> list[str]:
        lines = []
        for name, srv in self.servers.items():
            if srv.running:
                lines.append(
                    f"  ✓ {name}  tools:{len(srv.tools)} resources:{len(srv.resources)} prompts:{len(srv.prompts)}"
                )
            elif srv.error:
                lines.append(f"  ✗ {name}  {srv.error}")
            else:
                lines.append(f"  · {name}  (not running)")
        return lines

    # ---------- tool exposure to the model ----------

    def tool_schemas(self) -> list[dict]:
        """Return Anthropic tool schemas for every MCP tool + synthetic resource tools."""
        out: list[dict] = []
        for srv_name, srv in self.servers.items():
            if not srv.running:
                continue
            for tool in srv.tools:
                t_name = tool.get("name", "")
                if not t_name:
                    continue
                schema = tool.get("inputSchema") or {"type": "object", "properties": {}}
                desc = tool.get("description") or t_name
                out.append({
                    "name": _ns_tool(srv_name, t_name),
                    "description": f"[mcp:{srv_name}] {desc}",
                    "input_schema": schema,
                })
            # Synthetic resource tools if the server has resources or templates
            if srv.resources or srv.resource_templates:
                out.append({
                    "name": _ns_tool(srv_name, "list_resources"),
                    "description": f"[mcp:{srv_name}] List available resources on this MCP server.",
                    "input_schema": {"type": "object", "properties": {}},
                })
                out.append({
                    "name": _ns_tool(srv_name, "read_resource"),
                    "description": f"[mcp:{srv_name}] Read an MCP resource by URI.",
                    "input_schema": {
                        "type": "object",
                        "properties": {"uri": {"type": "string"}},
                        "required": ["uri"],
                    },
                })
        return out

    # ---------- dispatch ----------

    def is_mcp_tool(self, name: str) -> bool:
        return name.startswith("mcp__")

    def call(self, name: str, args: dict) -> str:
        srv_name, tool_name = _parse_ns(name)
        if srv_name is None:
            return f"error: malformed MCP tool name: {name}"
        srv = self.servers.get(srv_name)
        if not srv:
            return f"error: unknown MCP server: {srv_name}"
        if not srv.running:
            return f"error: server {srv_name} not running ({srv.error or 'stopped'})"

        # synthetic tools
        if tool_name == "list_resources":
            return _format_resources(srv)
        if tool_name == "read_resource":
            uri = args.get("uri")
            if not uri:
                return "error: missing 'uri'"
            return srv.read_resource(uri)

        return srv.call_tool(tool_name, args or {})


def _ns_tool(server: str, tool: str) -> str:
    return f"mcp__{_safe(server)}__{_safe(tool)}"


def _parse_ns(name: str) -> tuple[Optional[str], Optional[str]]:
    if not name.startswith("mcp__"):
        return None, None
    rest = name[len("mcp__"):]
    parts = rest.split("__", 1)
    if len(parts) != 2:
        return None, None
    return parts[0], parts[1]


def _safe(s: str) -> str:
    # tool/server names go into the API; Anthropic-compatible servers usually allow [a-zA-Z0-9_-]+
    return "".join(ch if (ch.isalnum() or ch in "_-") else "_" for ch in s)


def _format_resources(srv: MCPServer) -> str:
    out = []
    if srv.resources:
        out.append("resources:")
        for r in srv.resources:
            uri = r.get("uri", "")
            name = r.get("name", "")
            mime = r.get("mimeType", "")
            desc = r.get("description", "")
            out.append(f"  {uri}  [{mime}]  {name}  {desc}".rstrip())
    if srv.resource_templates:
        out.append("resource templates:")
        for r in srv.resource_templates:
            out.append(f"  {r.get('uriTemplate','')}  {r.get('name','')}  {r.get('description','')}".rstrip())
    return "\n".join(out) or "(none)"
