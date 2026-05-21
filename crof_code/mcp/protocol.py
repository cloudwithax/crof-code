"""MCP protocol layer: JSON-RPC 2.0 over stdio or Streamable HTTP.

Both transports expose the same interface:
    .request(method, params, timeout) -> result
    .notify(method, params)
    .alive() -> bool
    .close()
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import urllib.error
import urllib.request
from queue import Queue
from typing import Optional


class MCPError(Exception):
    pass


class StdioTransport:
    def __init__(self, command: str, args: list[str], env: Optional[dict] = None,
                 cwd: Optional[str] = None):
        if not command:
            raise MCPError("missing 'command' for stdio MCP server")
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
            raise MCPError(f"command not found: {command}") from e
        except Exception as e:
            raise MCPError(f"failed to spawn {command}: {e}") from e

        self._id_counter = 0
        self._lock = threading.Lock()
        self._responses: dict[int, tuple[str, object]] = {}
        self._response_events: dict[int, threading.Event] = {}
        self.notifications: Queue = Queue()
        self.server_requests: Queue = Queue()
        self._closed = False
        self._stderr_lines: list[str] = []

        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        self._stderr_reader = threading.Thread(target=self._stderr_loop, daemon=True)
        self._stderr_reader.start()

    # ---------- background readers ----------

    def _read_loop(self) -> None:
        try:
            while not self._closed:
                line = self.proc.stdout.readline()
                if not line:
                    break
                try:
                    text = line.decode("utf-8", errors="replace").strip()
                except Exception:
                    continue
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    continue
                self._dispatch(msg)
        except Exception:
            pass
        finally:
            # wake any waiters so they don't hang on dead server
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
            # server-initiated request (sampling, roots, etc.) — we don't handle, but record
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
            raise MCPError(f"timeout waiting for {method}")
        with self._lock:
            kind, value = self._responses.pop(mid, ("error", {"message": "no response (server died?)"}))
        if kind == "error":
            err_msg = value.get("message", str(value)) if isinstance(value, dict) else str(value)
            raise MCPError(f"{method}: {err_msg}")
        return value

    def notify(self, method: str, params: Optional[dict] = None) -> None:
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._write(msg)

    def _write(self, msg: dict) -> None:
        data = (json.dumps(msg) + "\n").encode()
        try:
            self.proc.stdin.write(data)
            self.proc.stdin.flush()
        except (BrokenPipeError, ValueError, OSError) as e:
            raise MCPError(f"server stdin closed: {e}")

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
            self.proc.wait(timeout=2)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


class HttpTransport:
    """MCP Streamable HTTP transport.

    POST JSON-RPC to the configured URL with Accept: application/json, text/event-stream.
    If the server replies application/json, parse the single response.
    If text/event-stream, read SSE events until we see one matching our request id.
    Session is maintained via the Mcp-Session-Id response/request header.
    """

    def __init__(self, url: str, headers: Optional[dict] = None, timeout: float = 60.0):
        if not url:
            raise MCPError("missing 'url' for http MCP server")
        self.url = url
        self.headers = {str(k): str(v) for k, v in (headers or {}).items()}
        self.timeout = timeout
        self.session_id: Optional[str] = None
        self._id_counter = 0
        self._lock = threading.Lock()
        self._closed = False
        self.notifications: Queue = Queue()
        self.server_requests: Queue = Queue()

    def request(self, method: str, params: Optional[dict] = None, timeout: Optional[float] = None):
        with self._lock:
            self._id_counter += 1
            mid = self._id_counter
        body = {"jsonrpc": "2.0", "id": mid, "method": method}
        if params is not None:
            body["params"] = params
        return self._post(body, expect_response=True, timeout=timeout or self.timeout, mid=mid)

    def notify(self, method: str, params: Optional[dict] = None) -> None:
        body = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            body["params"] = params
        self._post(body, expect_response=False, timeout=self.timeout)

    def _post(self, body: dict, expect_response: bool, timeout: float, mid: Optional[int] = None):
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "crof-code/0.1",
        }
        headers.update(self.headers)
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id

        data = json.dumps(body).encode()
        req = urllib.request.Request(self.url, data=data, headers=headers, method="POST")
        try:
            resp = urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            try:
                detail = e.read().decode(errors="replace")[:500]
            except Exception:
                detail = ""
            raise MCPError(f"HTTP {e.code}: {detail}") from None
        except urllib.error.URLError as e:
            raise MCPError(f"network error: {e.reason}") from None

        # Capture session id from the first response that provides one.
        sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
        if sid and not self.session_id:
            self.session_id = sid

        status = resp.status
        if not expect_response:
            try:
                resp.read()
            except Exception:
                pass
            return None

        ctype = (resp.headers.get("Content-Type") or "").lower()
        if "text/event-stream" in ctype:
            return self._read_sse(resp, mid)
        # application/json or unknown -> read whole body
        raw = resp.read()
        if not raw:
            if status == 202:
                return None
            raise MCPError("empty response body")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as e:
            raise MCPError(f"invalid JSON response: {e}") from None
        return self._extract(payload, mid)

    def _read_sse(self, resp, mid: Optional[int]):
        for raw in resp:
            line = raw.decode("utf-8", errors="replace").rstrip("\n").rstrip("\r")
            if not line or line.startswith(":") or line.startswith("event:"):
                continue
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data:
                continue
            try:
                msg = json.loads(data)
            except json.JSONDecodeError:
                continue
            # server-initiated notifications/requests are queued, not returned
            if isinstance(msg, dict):
                if "id" in msg and ("result" in msg or "error" in msg):
                    if msg.get("id") == mid:
                        return self._extract(msg, mid)
                elif "method" in msg and "id" in msg:
                    self.server_requests.put(msg)
                elif "method" in msg:
                    self.notifications.put(msg)
        raise MCPError(f"SSE stream ended without response for id {mid}")

    def _extract(self, msg: dict, _mid):
        if "error" in msg and msg.get("error") is not None:
            err = msg["error"]
            if isinstance(err, dict):
                raise MCPError(err.get("message", json.dumps(err)))
            raise MCPError(str(err))
        return msg.get("result")

    def alive(self) -> bool:
        return not self._closed

    def stderr_tail(self, n: int = 10) -> list[str]:
        return []

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if not self.session_id:
            return
        # best-effort session termination
        try:
            req = urllib.request.Request(
                self.url, method="DELETE",
                headers={**self.headers, "Mcp-Session-Id": self.session_id,
                         "User-Agent": "crof-code/0.1"},
            )
            urllib.request.urlopen(req, timeout=5).read()
        except Exception:
            pass
