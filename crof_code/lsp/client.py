"""LSP client: manages a connection to one LSP server.

Handles the initialize handshake, textDocument/didOpen, textDocument/didChange,
and collects diagnostics via textDocument/publishDiagnostics notifications
and textDocument/diagnostic pull requests.
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Callable
from urllib.request import pathname2url

from crof_code.lsp.protocol import LSPTransport, LSPError


# ---------- types ----------

@dataclass
class Diagnostic:
    """Represents one LSP diagnostic."""
    range: dict  # {"start": {"line": int, "character": int}, "end": ...}
    message: str
    severity: int = 1  # 1=Error, 2=Warning, 3=Info, 4=Hint
    code: str | int | None = None
    source: str | None = None

    @property
    def severity_label(self) -> str:
        return {1: "error", 2: "warning", 3: "info", 4: "hint"}.get(self.severity, "unknown")

    def pretty(self) -> str:
        loc = f"L{self.range['start']['line'] + 1}:{self.range['start']['character'] + 1}"
        return f"  {loc}  [{self.severity_label.upper()}]  {self.message}"


DiagnosticSeverity = {
    "Error": 1,
    "Warning": 2,
    "Info": 3,
    "Hint": 4,
}


# ---------- client ----------

class LSPClient:
    """Manages one LSP server connection through its lifecycle."""

    DIAGNOSTICS_DEBOUNCE_MS = 200
    DIAGNOSTICS_WAIT_TIMEOUT_MS = 10_000
    INIT_TIMEOUT_MS = 45_000

    def __init__(self, server_id: str, root: str,
                 transport: LSPTransport,
                 initialization_options: Optional[dict] = None):
        self.server_id = server_id
        self.root = root
        self.transport = transport
        self.initialization_options = initialization_options or {}

        # Server capabilities (populated after initialize)
        self.capabilities: dict = {}

        # Push diagnostics: keyed by file path
        self.push_diagnostics: dict[str, list[Diagnostic]] = {}

        # Pull diagnostics: keyed by file path
        self.pull_diagnostics: dict[str, list[Diagnostic]] = {}

        # Track open files and their versions
        self._files: dict[str, int] = {}  # path -> version

        # When each file's last publish happened
        self._published: dict[str, float] = {}  # path -> timestamp

        # Callbacks
        self.on_diagnostics: Optional[Callable[[str, list[Diagnostic]], None]] = None

        # Lock
        self._lock = threading.Lock()

        # Background notification listener
        self._listening = True
        self._listener = threading.Thread(target=self._notification_loop, daemon=True)
        self._listener.start()

    # ---------- public API ----------

    @property
    def initialized(self) -> bool:
        return bool(self.capabilities)

    def initialize(self) -> None:
        """Perform the LSP initialize handshake."""
        uri = pathname_to_uri(self.root)
        result = self.transport.request("initialize", {
            "processId": os.getpid(),
            "rootUri": uri,
            "capabilities": {
                "textDocument": {
                    "synchronization": {
                        "didOpen": True,
                        "didChange": True,
                    },
                    "diagnostic": {
                        "dynamicRegistration": True,
                        "relatedDocumentSupport": True,
                    },
                    "publishDiagnostics": {
                        "versionSupport": False,
                    },
                },
                "workspace": {
                    "configuration": True,
                    "didChangeWatchedFiles": {
                        "dynamicRegistration": True,
                    },
                },
                "window": {
                    "workDoneProgress": True,
                },
            },
            "initializationOptions": self.initialization_options,
            "workspaceFolders": [
                {"name": "workspace", "uri": uri},
            ],
        }, timeout=self.INIT_TIMEOUT_MS / 1000.0)

        self.capabilities = result.get("capabilities", {})

        # Send initialized notification
        self.transport.notify("initialized", {})

        # Send workspace/didChangeConfiguration if we have options
        if self.initialization_options:
            self.transport.notify("workspace/didChangeConfiguration", {
                "settings": self.initialization_options,
            })

    def open_file(self, path: str) -> int:
        """Notify the server about a newly opened file. Returns version number."""
        abs_path = str(Path(path).resolve())

        try:
            with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
                text = f.read()
        except Exception as e:
            raise LSPError(f"cannot read {abs_path}: {e}")

        ext = os.path.splitext(abs_path)[1].lower()
        lang_id = EXTENSION_LANGUAGE_MAP.get(ext, "plaintext")
        uri = pathname_to_uri(abs_path)

        self.transport.notify("textDocument/didOpen", {
            "textDocument": {
                "uri": uri,
                "languageId": lang_id,
                "version": 0,
                "text": text,
            },
        })

        with self._lock:
            self._files[abs_path] = 0

        return 0

    def change_file(self, path: str) -> int:
        """Notify the server about a file change. Reads the file from disk."""
        abs_path = str(Path(path).resolve())

        try:
            with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
                text = f.read()
        except Exception as e:
            raise LSPError(f"cannot read {abs_path}: {e}")

        uri = pathname_to_uri(abs_path)

        with self._lock:
            version = self._files.get(abs_path, -1) + 1
            self._files[abs_path] = version

        self.transport.notify("textDocument/didChange", {
            "textDocument": {
                "uri": uri,
                "version": version,
            },
            "contentChanges": [
                {"text": text},
            ],
        })

        # Also send didChangeWatchedFiles
        self.transport.notify("workspace/didChangeWatchedFiles", {
            "changes": [
                {"uri": uri, "type": 2},  # 2 = Changed
            ],
        })

        return version

    def touch_file(self, path: str, wait_for_diagnostics: bool = False) -> int:
        """Open or update a file. Returns version number."""
        abs_path = str(Path(path).resolve())

        with self._lock:
            is_new = abs_path not in self._files

        if is_new:
            version = self.open_file(abs_path)
        else:
            version = self.change_file(abs_path)

        if wait_for_diagnostics:
            self.wait_for_diagnostics(abs_path, version)

        return version

    def wait_for_diagnostics(self, path: str, version: int,
                             timeout_ms: int | None = None) -> list[Diagnostic]:
        """Wait for diagnostics on a file after a change."""
        timeout_ms = timeout_ms or self.DIAGNOSTICS_WAIT_TIMEOUT_MS
        abs_path = str(Path(path).resolve())
        deadline = time.monotonic() + timeout_ms / 1000.0

        # Wait for a new push notification
        while time.monotonic() < deadline:
            with self._lock:
                if abs_path in self.push_diagnostics:
                    break
            # Try requesting pull diagnostics
            self._request_pull_diagnostics(abs_path)
            time.sleep(0.05)

        return self.get_diagnostics(abs_path)

    def get_diagnostics(self, path: str) -> list[Diagnostic]:
        """Get merged diagnostics (push + pull) for a file."""
        abs_path = str(Path(path).resolve())
        with self._lock:
            push = self.push_diagnostics.get(abs_path, [])
            pull = self.pull_diagnostics.get(abs_path, [])
        return self._dedupe(push + pull)

    def all_diagnostics(self) -> dict[str, list[Diagnostic]]:
        """Get all diagnostics across all files."""
        with self._lock:
            all_keys = set(self.push_diagnostics.keys()) | set(self.pull_diagnostics.keys())
            result = {}
            for k in all_keys:
                push = self.push_diagnostics.get(k, [])
                pull = self.pull_diagnostics.get(k, [])
                result[k] = self._dedupe(push + pull)
            return result

    def shutdown(self) -> None:
        """Shut down the server connection."""
        self._listening = False
        try:
            self.transport.request("shutdown", {}, timeout=5.0)
            self.transport.notify("exit", {})
        except Exception:
            pass
        self.transport.close()

    # ---------- internals ----------

    def _notification_loop(self) -> None:
        """Process incoming notifications and server requests."""
        while self._listening:
            # Handle requests from the server (these require responses).
            while True:
                try:
                    req = self.transport.server_requests.get_nowait()
                except Exception:
                    break
                if req:
                    self._handle_server_request(req)

            try:
                msg = self.transport.notifications.get(timeout=0.5)
            except Exception:
                continue
            if not msg:
                continue
            self._handle_notification(msg)

        # Drain remaining messages on shutdown.
        while True:
            try:
                msg = self.transport.notifications.get_nowait()
            except Exception:
                break
            if msg:
                self._handle_notification(msg)

        while True:
            try:
                msg = self.transport.server_requests.get_nowait()
            except Exception:
                break
            self._handle_server_request(msg)

    def _handle_notification(self, msg: dict) -> None:
        method = msg.get("method")
        params = msg.get("params", {})

        if method == "textDocument/publishDiagnostics":
            uri = params.get("uri", "")
            diagnostics_data = params.get("diagnostics", [])
            file_path = uri_to_pathname(uri)
            if not file_path:
                return

            diags = [Diagnostic(
                range=d["range"],
                message=d["message"],
                severity=d.get("severity", 1),
                code=d.get("code"),
                source=d.get("source"),
            ) for d in diagnostics_data]

            with self._lock:
                self.push_diagnostics[file_path] = diags

            if self.on_diagnostics:
                self.on_diagnostics(file_path, diags)

    def _handle_server_request(self, msg: dict) -> None:
        request_id = msg.get("id")
        if request_id is None:
            return

        method = msg.get("method")
        params = msg.get("params", {})

        result = None
        if method == "workspace/configuration":
            items = params.get("items") if isinstance(params, dict) else None
            if isinstance(items, list):
                result = [self.initialization_options for _ in items]
            else:
                result = [self.initialization_options]
        elif method == "workspace/workspaceFolders":
            result = [{"name": "workspace", "uri": pathname_to_uri(self.root)}]

        try:
            self.transport.respond(request_id, result=result)
        except Exception:
            pass

    def _request_pull_diagnostics(self, path: str) -> None:
        """Request diagnostics via pull (textDocument/diagnostic) if supported."""
        uri = pathname_to_uri(path)
        try:
            result = self.transport.request(
                "textDocument/diagnostic",
                {"textDocument": {"uri": uri}},
                timeout=3.0,
            )
        except (LSPError, Exception):
            return

        if not result:
            return

        items = result.get("items", [])
        diags = [Diagnostic(
            range=d["range"],
            message=d["message"],
            severity=d.get("severity", 1),
            code=d.get("code"),
            source=d.get("source"),
        ) for d in items]

        with self._lock:
            self.pull_diagnostics[path] = diags

    @staticmethod
    def _dedupe(diagnostics: list[Diagnostic]) -> list[Diagnostic]:
        """Deduplicate diagnostics by their key attributes."""
        seen = set()
        result = []
        for d in diagnostics:
            key = (d.range["start"]["line"], d.range["start"]["character"],
                   d.range["end"]["line"], d.range["end"]["character"],
                   d.message, d.severity)
            if key not in seen:
                seen.add(key)
                result.append(d)
        return result


# ---------- helpers ----------

EXTENSION_LANGUAGE_MAP = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".jsx": "javascriptreact",
    ".ts": "typescript",
    ".tsx": "typescriptreact",
    ".mjs": "javascript",
    ".mts": "typescript",
    ".cjs": "javascript",
    ".cts": "typescript",
    ".go": "go",
    ".rs": "rust",
    ".rb": "ruby",
    ".rake": "ruby",
    ".gemspec": "ruby",
    ".java": "java",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".swift": "swift",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".hxx": "cpp",
    ".cs": "csharp",
    ".csx": "csharp",
    ".fs": "fsharp",
    ".fsx": "fsharp",
    ".fsi": "fsharp",
    ".php": "php",
    ".lua": "lua",
    ".zig": "zig",
    ".zon": "zig",
    ".sh": "shellscript",
    ".bash": "shellscript",
    ".zsh": "shellscript",
    ".nix": "nix",
    ".tf": "terraform",
    ".tfvars": "terraform",
    ".vue": "vue",
    ".svelte": "svelte",
    ".astro": "astro",
    ".ex": "elixir",
    ".exs": "elixir",
    ".clj": "clojure",
    ".cljs": "clojure",
    ".cljc": "clojure",
    ".edn": "clojure",
    ".hs": "haskell",
    ".lhs": "haskell",
    ".jl": "julia",
    ".dart": "dart",
    ".ml": "ocaml",
    ".mli": "ocaml",
    ".gleam": "gleam",
    ".typ": "typst",
    ".typc": "typst",
    ".prisma": "prisma",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".json": "json",
    ".jsonc": "jsonc",
    ".css": "css",
    ".html": "html",
    ".tex": "latex",
    ".bib": "latex",
    ".dockerfile": "dockerfile",
    ".prisma": "prisma",
    ".vue": "vue",
    ".svelte": "svelte",
}


def pathname_to_uri(path: str) -> str:
    """Convert a file path to a file:// URI for LSP."""
    abs_path = str(Path(path).resolve())
    return "file://" + pathname2url(abs_path)


def uri_to_pathname(uri: str) -> str | None:
    """Convert a file:// URI back to a file path."""
    if not uri.startswith("file://"):
        return None
    from urllib.request import url2pathname
    return url2pathname(uri[7:])
