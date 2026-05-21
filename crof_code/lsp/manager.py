"""LSP Manager: startup, file routing, diagnostics aggregation.

Manages a set of LSP server clients. Routes file changes to the right server,
collects diagnostics, and exposes a unified view.

Configuration:
  LSP servers can be configured via crof config under an "lsp" key:
    {"lsp": true}               -- enable all built-in servers
    {"lsp": {}}                 -- enable all built-in servers
    {"lsp": {"pyright": {"disabled": true}}}   -- disable a server
    {"lsp": {"myserver": {"command": ["...", "--stdio"], "extensions": [".ext"]}}} -- custom server
    {"lsp": false}              -- disable all LSP
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from crof_code.lsp.protocol import LSPTransport
from crof_code.lsp.client import LSPClient, Diagnostic
from crof_code.lsp.servers import (
    BUILTIN_SERVERS,
    LSPServerDef,
    find_root,
    resolve_server_command,
)


@dataclass
class LSPConfig:
    """Per-server configuration overrides."""
    disabled: bool = False
    command: list[str] | None = None
    extensions: list[str] | None = None
    env: dict[str, str] | None = None
    initialization: dict | None = None


class LSPManager:
    """Manages LSP servers and their clients."""

    def __init__(self, cwd: str,
                 enabled: bool = True,
                 server_configs: dict[str, LSPConfig] | None = None):
        self.cwd = cwd
        self._enabled = enabled
        self._server_configs: dict[str, LSPConfig] = server_configs or {}

        # Active clients: server_id -> LSPClient
        self._clients: dict[str, LSPClient] = {}

        # Configured server definitions (built-in + custom, after config filtering)
        self._server_defs: dict[str, LSPServerDef] = {}

        # Which server handles which file extension (server_id -> list[ext])
        self._extension_map: dict[str, list[str]] = {}

        # Servers that failed to start (avoid retry loops until /lsp reload)
        self._failed_servers: set[str] = set()

        # Lock
        self._lock = threading.Lock()

        # Startup state
        self._started = False
        self._errors: list[str] = []

        # Callbacks
        self.on_diagnostics: Optional[callable] = None

    # ---------- startup ----------

    def start(self) -> None:
        """Discover configured LSP servers.

        Servers are started lazily on first matching file touch.
        """
        if not self._enabled:
            return
        if self._started:
            return

        # Build the list of active servers
        active_servers: dict[str, LSPServerDef] = {}

        # Start with built-in servers
        for sid, sdef in BUILTIN_SERVERS.items():
            config = self._server_configs.get(sid)
            if config and config.disabled:
                continue
            active_servers[sid] = self._clone_server_def(sdef)

        # Apply custom server overrides
        for name, config in self._server_configs.items():
            if config.disabled:
                active_servers.pop(name, None)
                continue
            if name in BUILTIN_SERVERS:
                if config.command:
                    active_servers[name].command = config.command[:]
                if config.extensions:
                    active_servers[name].extensions = config.extensions[:]
                if config.env:
                    merged_env = dict(active_servers[name].env)
                    merged_env.update(config.env)
                    active_servers[name].env = merged_env
                if config.initialization:
                    merged_init = dict(active_servers[name].initialization)
                    merged_init.update(config.initialization)
                    active_servers[name].initialization = merged_init
            else:
                # This is a custom server
                if config.command and config.extensions:
                    active_servers[name] = LSPServerDef(
                        id=name,
                        extensions=config.extensions,
                        root_markers=[],
                        command=config.command,
                        env=config.env or {},
                        initialization=config.initialization or {},
                    )

        with self._lock:
            self._server_defs = active_servers
            self._extension_map = {sid: list(sdef.extensions) for sid, sdef in active_servers.items()}
            self._failed_servers.clear()
            self._errors.clear()
            self._started = True

    def _start_server(self, sid: str, sdef: LSPServerDef, file_path: str | None = None) -> None:
        """Start one LSP server."""
        with self._lock:
            if sid in self._clients or sid in self._failed_servers:
                return

        try:
            # Find project root
            root = self.cwd
            if sdef.root_markers:
                probe = file_path or self.cwd
                found = find_root(probe, sdef.root_markers, stop_dir=self.cwd,
                                  exclude=sdef.root_exclude)
                if found is not None:
                    root = found
                elif file_path:
                    root = str(Path(file_path).resolve().parent)

            # Resolve command
            cmd, env, err = resolve_server_command(sdef, root)
            if err:
                # Not a fatal error for auto-install servers — just skip
                with self._lock:
                    self._errors.append(f"[{sid}] {err}")
                    self._failed_servers.add(sid)
                return

            if not cmd:
                with self._lock:
                    self._errors.append(f"[{sid}] no command resolved")
                    self._failed_servers.add(sid)
                return

            # Merge user env
            config = self._server_configs.get(sid)
            if config and config.env:
                env.update(config.env)

            initialization = dict(sdef.initialization)
            if config and config.initialization:
                initialization.update(config.initialization)

            # Create transport and client
            transport = LSPTransport(
                command=cmd[0],
                args=cmd[1:],
                env=env or None,
                cwd=root,
            )

            client = LSPClient(
                server_id=sid,
                root=root,
                transport=transport,
                initialization_options=initialization or None,
            )
            if self.on_diagnostics:
                client.on_diagnostics = self.on_diagnostics

            # Initialize
            client.initialize()

            with self._lock:
                self._clients[sid] = client
                self._failed_servers.discard(sid)

        except Exception as e:
            with self._lock:
                self._errors.append(f"[{sid}] {e}")
                self._failed_servers.add(sid)

    # ---------- file operations ----------

    def touch_file(self, path: str, wait_for_diagnostics: bool = False) -> dict[str, list[Diagnostic]]:
        """Notify all relevant LSP servers about a file change.

        Returns diagnostics from all servers for this file.
        """
        if not self._started:
            self.start()

        self._ensure_servers_for_file(path)

        results: dict[str, list[Diagnostic]] = {}

        with self._lock:
            clients = list(self._clients.items())

        for sid, client in clients:
            if self._matches_extension(path, sid):
                try:
                    client.touch_file(path, wait_for_diagnostics=False)
                    if wait_for_diagnostics:
                        diags = client.wait_for_diagnostics(path, 0)
                    else:
                        diags = client.get_diagnostics(path)
                    if diags:
                        results[sid] = diags
                except Exception:
                    pass

        return results

    def get_diagnostics(self, path: str | None = None) -> dict[str, dict[str, list[Diagnostic]]]:
        """Get diagnostics, optionally filtered to a file path.

        Returns: {server_id: {file_path: [Diagnostic, ...]}}
        """
        if path:
            if not self._started:
                self.start()
            self._ensure_servers_for_file(path)

        result: dict[str, dict[str, list[Diagnostic]]] = {}
        with self._lock:
            for sid, client in self._clients.items():
                if path and not self._matches_extension(path, sid):
                    continue
                try:
                    if path:
                        diags = client.get_diagnostics(path)
                        if diags:
                            result[sid] = {path: diags}
                    else:
                        all_d = client.all_diagnostics()
                        if all_d:
                            result[sid] = all_d
                except Exception:
                    pass
        return result

    def all_diagnostics_flat(self) -> dict[str, list[Diagnostic]]:
        """Get all diagnostics as {file_path: [Diagnostic, ...]} across all servers."""
        flat: dict[str, list[Diagnostic]] = {}
        with self._lock:
            for client in self._clients.values():
                try:
                    for fpath, diags in client.all_diagnostics().items():
                        flat.setdefault(fpath, []).extend(diags)
                except Exception:
                    pass
        return flat

    def hover(self, path: str, line: int, character: int) -> str | None:
        """Get hover information at a position."""
        if not self._started:
            self.start()
        self._ensure_servers_for_file(path)
        client = self._get_client_for_file(path)
        if not client:
            return None

        abs_path = str(Path(path).resolve())
        uri = "file://" + abs_path
        try:
            result = client.transport.request("textDocument/hover", {
                "textDocument": {"uri": uri},
                "position": {"line": line, "character": character},
            }, timeout=5.0)
            if result:
                contents = result.get("contents", {})
                if isinstance(contents, str):
                    return contents
                if isinstance(contents, dict):
                    val = contents.get("value", "")
                    return str(val) if val else None
                if isinstance(contents, list):
                    parts = []
                    for c in contents:
                        if isinstance(c, str):
                            parts.append(c)
                        elif isinstance(c, dict):
                            parts.append(c.get("value", ""))
                    return "\n".join(parts) if parts else None
                return str(contents) if contents else None
        except Exception:
            pass
        return None

    def definition(self, path: str, line: int, character: int) -> list[dict]:
        """Go to definition."""
        if not self._started:
            self.start()
        self._ensure_servers_for_file(path)
        client = self._get_client_for_file(path)
        if not client:
            return []

        abs_path = str(Path(path).resolve())
        uri = "file://" + abs_path
        try:
            result = client.transport.request("textDocument/definition", {
                "textDocument": {"uri": uri},
                "position": {"line": line, "character": character},
            }, timeout=5.0)
            if isinstance(result, list):
                return result
            if isinstance(result, dict):
                return [result]
            return []
        except Exception:
            return []

    def references(self, path: str, line: int, character: int) -> list[dict]:
        """Find references."""
        if not self._started:
            self.start()
        self._ensure_servers_for_file(path)
        client = self._get_client_for_file(path)
        if not client:
            return []

        abs_path = str(Path(path).resolve())
        uri = "file://" + abs_path
        try:
            result = client.transport.request("textDocument/references", {
                "textDocument": {"uri": uri},
                "position": {"line": line, "character": character},
                "context": {"includeDeclaration": True},
            }, timeout=5.0)
            return result if isinstance(result, list) else []
        except Exception:
            return []

    # ---------- lifecycle ----------

    def stop(self) -> None:
        """Shut down all LSP clients."""
        with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
            self._failed_servers.clear()
            self._errors.clear()
            self._started = False
        for client in clients:
            try:
                client.shutdown()
            except Exception:
                pass

    # ---------- status ----------

    @property
    def active(self) -> bool:
        return self._enabled and bool(self._clients)

    @property
    def enabled(self) -> bool:
        return self._enabled

    def status(self) -> list[str]:
        """Return human-readable status lines."""
        lines = []
        if not self._enabled:
            lines.append("  LSP: disabled")
            return lines

        with self._lock:
            if not self._clients and not self._errors:
                total = len(self._server_defs)
                if total:
                    lines.append(f"  LSP: enabled, lazy startup (0/{total} server(s) running)")
                else:
                    lines.append("  LSP: enabled, no servers configured")
                return lines

            total = len(self._server_defs)
            lines.append(f"  LSP: {len(self._clients)} / {total} server(s) running")
            for sid, client in sorted(self._clients.items()):
                exts = ", ".join(self._extension_map.get(sid, []))
                lines.append(f"    ✓ {sid}  [{exts}]")
                diag_count = sum(len(v) for v in client.all_diagnostics().values())
                if diag_count:
                    lines.append(f"        {diag_count} diagnostic(s)")

            if self._errors:
                lines.append(f"  {len(self._errors)} server error(s):")
                for err in self._errors[-5:]:
                    lines.append(f"    ✗ {err}")

        return lines

    # ---------- helpers ----------

    def _matches_extension(self, path: str, server_id: str) -> bool:
        ext = os.path.splitext(path)[1].lower()
        base = os.path.basename(path).lower()
        exts = self._extension_map.get(server_id, [])
        for marker in exts:
            m = marker.lower()
            if m.startswith("."):
                if ext == m:
                    return True
            elif base == m:
                return True
        return False

    def _get_client_for_file(self, path: str) -> LSPClient | None:
        with self._lock:
            for sid, client in self._clients.items():
                if self._matches_extension(path, sid):
                    return client
        return None

    def _matching_server_ids(self, path: str) -> list[str]:
        with self._lock:
            server_ids = list(self._server_defs.keys())
        return [sid for sid in server_ids if self._matches_extension(path, sid)]

    def _ensure_servers_for_file(self, path: str) -> None:
        for sid in self._matching_server_ids(path):
            with self._lock:
                if sid in self._clients or sid in self._failed_servers:
                    continue
                sdef = self._server_defs.get(sid)
            if sdef is None:
                continue
            self._start_server(sid, sdef, file_path=path)

    @staticmethod
    def _clone_server_def(sdef: LSPServerDef) -> LSPServerDef:
        return LSPServerDef(
            id=sdef.id,
            extensions=list(sdef.extensions),
            root_markers=list(sdef.root_markers),
            root_exclude=list(sdef.root_exclude),
            command=list(sdef.command) if sdef.command else None,
            args=list(sdef.args),
            env=dict(sdef.env),
            initialization=dict(sdef.initialization),
            auto_install=sdef.auto_install,
            check_command=sdef.check_command,
        )

    def __del__(self):
        try:
            self.stop()
        except Exception:
            pass
