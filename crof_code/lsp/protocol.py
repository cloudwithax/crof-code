"""LSP protocol transport: JSON-RPC 2.0 over stdio.

LSP (Language Server Protocol) uses a very similar JSON-RPC over stdio
transport as MCP. We reuse the same pattern with LSP-specific framing.
All messages are Content-Length delimited (standard LSP wire format).
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from queue import Queue
from typing import Optional


class LSPError(Exception):
    pass


class LSPTransport:
    """JSON-RPC 2.0 over stdio using Content-Length headers (LSP spec)."""

    def __init__(self, command: str, args: list[str] | None = None,
                 env: dict[str, str] | None = None,
                 cwd: str | None = None):
        if not command:
            raise LSPError("missing 'command' for LSP server")
        merged_env = os.environ.copy()
        if env:
            merged_env.update({k: str(v) for k, v in env.items()})
        try:
            self.proc = subprocess.Popen(
                [command] + list(args or []),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=merged_env,
                cwd=cwd,
                bufsize=0,
            )
        except FileNotFoundError as e:
            raise LSPError(f"command not found: {command}") from e
        except Exception as e:
            raise LSPError(f"failed to spawn {command}: {e}") from e

        self._id_counter = 0
        self._lock = threading.Lock()
        self._responses: dict[int, tuple[str, object]] = {}
        self._response_events: dict[int, threading.Event] = {}
        self.notifications: Queue[dict] = Queue()
        self.server_requests: Queue[dict] = Queue()
        self._closed = False
        self._buffer = b""
        self._stderr_lines: list[str] = []

        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        self._stderr_reader = threading.Thread(target=self._stderr_loop, daemon=True)
        self._stderr_reader.start()

    # ---------- LSP wire format ----------

    def _read_message(self) -> Optional[dict]:
        """Read one LSP message from the stdout stream.

        LSP uses HTTP-like headers: 'Content-Length: N\\r\\n\\r\\n' followed by N bytes of JSON.
        """
        while True:
            # Try to parse a message from the buffer
            try:
                msg = self._parse_buffer()
                if msg is not None:
                    return msg
            except Exception:
                pass

            if self._closed or self.proc.poll() is not None:
                return None

            # Read more data
            try:
                chunk = self.proc.stdout.read(4096)
                if not chunk:
                    return None
                self._buffer += chunk
            except Exception:
                return None

    def _parse_buffer(self) -> Optional[dict]:
        """Try to parse exactly one LSP message from the buffer head."""
        # Look for Content-Length header
        header_end = self._buffer.find(b"\r\n\r\n")
        if header_end == -1:
            # Try \n\n as well (some servers are lenient)
            header_end = self._buffer.find(b"\n\n")
            if header_end == -1:
                return None
            sep_len = 2
        else:
            sep_len = 4

        header_part = self._buffer[:header_end].decode("utf-8", errors="replace")
        content_length = 0
        for line in header_part.split("\r\n") if sep_len == 4 else header_part.split("\n"):
            line = line.strip()
            if line.lower().startswith("content-length:"):
                try:
                    content_length = int(line.split(":", 1)[1].strip())
                except ValueError:
                    pass

        if content_length == 0:
            # No Content-Length found; try treating as MCP-style newline-delimited JSON
            nl = self._buffer.find(b"\n")
            if nl == -1:
                return None
            line = self._buffer[:nl].strip()
            self._buffer = self._buffer[nl + 1:]
            if line:
                try:
                    return json.loads(line)
                except json.JSONDecodeError:
                    return None
            return None

        body_start = header_end + sep_len
        body_end = body_start + content_length

        if len(self._buffer) < body_end:
            return None  # not enough data yet

        body = self._buffer[body_start:body_end].decode("utf-8", errors="replace")
        self._buffer = self._buffer[body_end:]

        try:
            return json.loads(body)
        except json.JSONDecodeError:
            return None

    def _read_loop(self) -> None:
        try:
            while not self._closed:
                msg = self._read_message()
                if msg is None:
                    break
                self._dispatch(msg)
        except Exception:
            pass
        finally:
            with self._lock:
                for evt in self._response_events.values():
                    evt.set()

    def _stderr_loop(self) -> None:
        try:
            while not self._closed:
                line = self.proc.stderr.readline()
                if not line:
                    break
                self._stderr_lines.append(line.decode("utf-8", errors="replace").rstrip())
                if len(self._stderr_lines) > 500:
                    self._stderr_lines = self._stderr_lines[-250:]
        except Exception:
            pass

    def _dispatch(self, msg: dict) -> None:
        if "id" in msg and ("result" in msg or "error" in msg):
            mid = msg["id"]
            with self._lock:
                if "error" in msg:
                    self._responses[mid] = ("error", msg["error"])
                else:
                    self._responses[mid] = ("result", msg.get("result"))
                evt = self._response_events.pop(mid, None)
            if evt:
                evt.set()
        elif "method" in msg and "id" in msg:
            self.server_requests.put(msg)
        elif "method" in msg:
            self.notifications.put(msg)

    # ---------- API ----------

    def request(self, method: str, params: Optional[dict] = None, timeout: float = 30.0):
        with self._lock:
            self._id_counter += 1
            mid = self._id_counter
            evt = threading.Event()
            self._response_events[mid] = evt
        msg = {"jsonrpc": "2.0", "id": mid, "method": method}
        if params is not None:
            msg["params"] = params
        self._write(msg)
        if not evt.wait(timeout):
            with self._lock:
                self._response_events.pop(mid, None)
            raise LSPError(f"timeout waiting for {method}")
        with self._lock:
            kind, value = self._responses.pop(mid, ("error", {"message": "no response (server died?)"}))
        if kind == "error":
            err_msg = value.get("message", str(value)) if isinstance(value, dict) else str(value)
            raise LSPError(f"{method}: {err_msg}")
        return value

    def notify(self, method: str, params: Optional[dict] = None) -> None:
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._write(msg)

    def respond(self, request_id: int | str, result=None, error: Optional[dict] = None) -> None:
        """Send a response to a server-initiated request."""
        msg = {"jsonrpc": "2.0", "id": request_id}
        if error is not None:
            msg["error"] = error
        else:
            msg["result"] = result
        self._write(msg)

    def _write(self, msg: dict) -> None:
        data = json.dumps(msg)
        # LSP wire format: Content-Length header + JSON body
        header = f"Content-Length: {len(data)}\r\n\r\n"
        try:
            self.proc.stdin.write(header.encode())
            self.proc.stdin.write(data.encode())
            self.proc.stdin.flush()
        except (BrokenPipeError, ValueError, OSError) as e:
            raise LSPError(f"server stdin closed: {e}")

    def alive(self) -> bool:
        return self.proc.poll() is None

    def stderr_tail(self, n: int = 10) -> list[str]:
        return self._stderr_lines[-n:]

    def close(self) -> None:
        self._closed = True
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.terminate()
            self.proc.wait(timeout=3)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass
