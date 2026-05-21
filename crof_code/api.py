"""crof.ai OpenAI-compatible HTTP client with SSE streaming.

The harness stores messages in OpenAI chat-completions shape end-to-end:

    {"role": "system",    "content": str}
    {"role": "user",      "content": str}
    {"role": "assistant", "content": str | None,
                          "tool_calls": [{id, type:"function",
                                          function:{name, arguments:str}}] }
    {"role": "tool",      "tool_call_id": str, "content": str}

`tools` follow OpenAI's function-tool schema:
    {"type":"function","function":{"name":str,"description":str,"parameters":dict}}

`assemble_stream` accumulates OpenAI chunks and returns:
    {"message":   dict (a complete assistant message),
     "finish_reason": str | None,
     "usage":     {"input_tokens": int, "output_tokens": int,
                   "reasoning_tokens": int}}
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Iterator, Optional

from crof_code.config import (
    BLOCKED_MODELS, Config, MODELS_API_URL, USAGE_API_URL, USER_AGENT,
)


class APIError(Exception):
    pass


class StreamInterruptedError(APIError):
    """Raised when the SSE connection closed (or the server hung up) before
    the model finished responding. Distinct from APIError so the agent can
    retry mid-stream truncations automatically without retrying on permanent
    failures."""


def _headers(cfg: Config, stream: bool) -> dict:
    if not cfg.api_key:
        raise APIError(
            "Missing API key. Set CROFAI_API_KEY in your environment "
            "or add it to ~/.crof/config.json."
        )
    h = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {cfg.api_key}",
        "User-Agent": USER_AGENT,
    }
    if stream:
        h["Accept"] = "text/event-stream"
    else:
        h["Accept"] = "application/json"
    return h


def _to_openai_tool(t: dict) -> dict:
    """Tool producers (tools.py, skills.py, mcp) emit `{name, description,
    input_schema}` — the Anthropic shape. Convert to OpenAI's function-tool
    shape at the wire boundary so producers don't need to know about it."""
    if t.get("type") == "function":
        return t  # already OpenAI-shaped
    return {
        "type": "function",
        "function": {
            "name": t.get("name", ""),
            "description": t.get("description", ""),
            "parameters": t.get("input_schema")
            or t.get("parameters")
            or {"type": "object", "properties": {}},
        },
    }


def _body(cfg: Config, messages: list, system: str, tools: list, stream: bool) -> bytes:
    msgs = list(messages)
    if system:
        msgs = [{"role": "system", "content": system}] + msgs
    payload: dict[str, Any] = {
        "model": cfg.model,
        "max_tokens": cfg.max_tokens,
        "messages": msgs,
        "stream": stream,
    }
    if tools:
        payload["tools"] = [_to_openai_tool(t) for t in tools]
    if stream:
        # Without this the usage block never arrives on the final chunk.
        payload["stream_options"] = {"include_usage": True}
    info = get_model_info(cfg, cfg.model)
    if cfg.reasoning_effort and info and info.get("supports_reasoning_effort"):
        payload["reasoning_effort"] = cfg.reasoning_effort
    return json.dumps(payload).encode()


def open_request(cfg: Config, messages: list, system: str, tools: list, stream: bool):
    """Open and return an HTTP connection to the API endpoint.

    Raises ``APIError`` on failure.  Wrapped with backoff by ``retry.py``;
    consumed by ``stream()`` / ``call()``.
    """
    # Each new request starts with a clean slate so a stale cancel flag from
    # the previous turn cannot suppress mid-stream retry detection.
    global _user_cancelled
    _user_cancelled = False
    url = cfg.api_url.rstrip("/") + "/chat/completions"
    req = urllib.request.Request(
        url, data=_body(cfg, messages, system, tools, stream),
        headers=_headers(cfg, stream),
    )
    try:
        return urllib.request.urlopen(req, timeout=300)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        raise APIError(f"HTTP {e.code}: {body}") from None
    except urllib.error.URLError as e:
        raise APIError(f"Network error: {e.reason}") from None


def get_usage(cfg: Config) -> dict:
    """Fetch live subscription usage from crof.ai. Returns dict like
    {"usable_requests": N, "credits": M}. Raises APIError on failure."""
    if not cfg.api_key:
        raise APIError("Missing API key.")
    req = urllib.request.Request(
        USAGE_API_URL,
        headers={
            "Authorization": f"Bearer {cfg.api_key}",
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        raise APIError(f"HTTP {e.code}: {body}") from None
    except urllib.error.URLError as e:
        raise APIError(f"Network error: {e.reason}") from None


def list_models(cfg: Config) -> list[dict]:
    """Fetch the crof.ai model catalog."""
    if not cfg.api_key:
        raise APIError("Missing API key.")
    req = urllib.request.Request(
        MODELS_API_URL,
        headers={
            "Authorization": f"Bearer {cfg.api_key}",
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        raise APIError(f"HTTP {e.code}: {body}") from None
    except urllib.error.URLError as e:
        raise APIError(f"Network error: {e.reason}") from None
    items = data.get("data") or data.get("models") or []
    return [it for it in items
            if isinstance(it, dict)
            and "id" in it
            and it["id"] not in BLOCKED_MODELS]


# Module-level reference to the current streaming HTTP response.
# Used by cancel_stream() to abort an in-flight request from another thread.
_current_response: Optional[Any] = None

# Marks whether the last stream termination was user-initiated. Set by
# cancel_stream(); reset by open_request() on each new call. iter_events()
# checks this to decide whether a mid-stream exception means "the user
# pressed Esc" (swallow, no retry) or "the network dropped" (re-raise as
# StreamInterruptedError so the agent can retry).
_user_cancelled: bool = False


def cancel_stream() -> None:
    """Close the current streaming HTTP response, if any.

    Thread-safe — called from the UI thread when the user hits Esc twice,
    while the worker thread is blocked in `for raw in resp`.
    """
    global _current_response, _user_cancelled
    # Set the flag BEFORE closing so the worker thread, which is about to
    # wake up with a connection-reset exception, observes user-initiated
    # cancellation rather than spontaneous network failure.
    _user_cancelled = True
    resp = _current_response
    if resp is not None:
        try:
            resp.close()
        except Exception:
            pass


_MODEL_CATALOG_CACHE: list[dict] | None = None


def get_model_info(cfg: Config, model_id: str) -> dict | None:
    """Return {'context_length': int, 'max_completion_tokens': int} for `model_id`,
    or None if the model isn't in the catalog. Catalog is cached per process."""
    global _MODEL_CATALOG_CACHE
    if _MODEL_CATALOG_CACHE is None:
        try:
            _MODEL_CATALOG_CACHE = list_models(cfg)
        except APIError:
            _MODEL_CATALOG_CACHE = []
    for it in _MODEL_CATALOG_CACHE:
        if it.get("id") == model_id:
            return {
                "context_length": it.get("context_length"),
                "max_completion_tokens": it.get("max_completion_tokens"),
                "supports_reasoning_effort": bool(it.get("reasoning_effort")),
            }
    return None


def refresh_model_catalog() -> None:
    global _MODEL_CATALOG_CACHE
    _MODEL_CATALOG_CACHE = None


def call(cfg: Config, messages: list, system: str, tools: list) -> dict:
    """Non-streaming call. Returns a dict shaped like the streaming result:
        {"message": assistant_msg, "finish_reason": str|None, "usage": {...}}.
    """
    resp = open_request(cfg, messages, system, tools, stream=False)
    body = json.loads(resp.read())
    choice = (body.get("choices") or [{}])[0]
    msg = choice.get("message") or {"role": "assistant", "content": None}
    u = body.get("usage") or {}
    return {
        "message": msg,
        "finish_reason": choice.get("finish_reason"),
        "usage": {
            "input_tokens": u.get("prompt_tokens", 0),
            "output_tokens": u.get("completion_tokens", 0),
            "reasoning_tokens": u.get("reasoning_tokens", 0),
        },
    }


def iter_events(resp) -> Iterator[dict]:
    """Yield parsed SSE ``data: ...`` JSON chunks from an open HTTP response.

    The caller is responsible for setting ``_current_response = resp``
    before calling this so that ``cancel_stream()`` can abort mid-stream.

    Raises ``StreamInterruptedError`` if the socket dies mid-iteration and
    the termination was not user-initiated (``cancel_stream``). The agent's
    streaming retry loop catches this to re-issue the request.
    """
    global _current_response
    transient_error: Optional[BaseException] = None
    try:
        for raw in resp:
            line = raw.decode("utf-8", errors="replace").rstrip("\n").rstrip("\r")
            if not line or line.startswith(":") or line.startswith("event:"):
                continue
            if line.startswith("data:"):
                data = line[5:].strip()
                if not data or data == "[DONE]":
                    if data == "[DONE]":
                        break
                    continue
                try:
                    yield json.loads(data)
                except json.JSONDecodeError:
                    continue
    except Exception as exc:
        # Distinguish user-initiated cancellation (cancel_stream → socket
        # close → connection-reset here) from spontaneous network failure.
        # The former is intentional; the latter is recoverable via retry.
        if not _user_cancelled:
            transient_error = exc
    finally:
        _current_response = None

    if transient_error is not None:
        raise StreamInterruptedError(
            f"connection closed mid-stream: {transient_error}"
        ) from transient_error


def stream(cfg: Config, messages: list, system: str, tools: list) -> Iterator[dict]:
    """Yield parsed OpenAI streaming chunks."""
    global _current_response
    resp = open_request(cfg, messages, system, tools, stream=True)
    _current_response = resp
    return iter_events(resp)


def assemble_stream(
    events: Iterator[dict],
    on_text=None,
    on_tool_start=None,
    on_reasoning=None,
) -> dict:
    """Consume OpenAI SSE chunks and assemble a final assistant message.

    Calls callbacks for live rendering:
      on_text(delta)      - each visible content delta
      on_reasoning(delta) - each reasoning_content delta (thinking trace)
      on_tool_start(name, id) - when a tool_call's name first appears

    Returns:
        {"message": assistant_msg, "finish_reason": str|None,
         "usage": {input_tokens, output_tokens, reasoning_tokens}}
    """
    content_parts: list[str] = []
    tool_calls: dict[int, dict] = {}
    tool_calls_started: set[int] = set()
    finish_reason: str | None = None
    usage = {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0}
    error_payload: dict | None = None

    for evt in events:
        if "error" in evt and isinstance(evt["error"], dict):
            error_payload = evt["error"]
            break

        choices = evt.get("choices") or []
        for choice in choices:
            delta = choice.get("delta") or {}

            text = delta.get("content")
            if text:
                content_parts.append(text)
                if on_text:
                    on_text(text)

            rtext = delta.get("reasoning_content")
            if rtext and on_reasoning:
                on_reasoning(rtext)

            for tc in delta.get("tool_calls") or []:
                idx = tc.get("index", 0)
                state = tool_calls.setdefault(idx, {
                    "id": None,
                    "type": "function",
                    "function": {"name": "", "arguments": ""},
                })
                if tc.get("id"):
                    state["id"] = tc["id"]
                if tc.get("type"):
                    state["type"] = tc["type"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    if not state["function"]["name"]:
                        state["function"]["name"] = fn["name"]
                if fn.get("arguments"):
                    state["function"]["arguments"] += fn["arguments"]

                if (idx not in tool_calls_started
                        and state["function"]["name"]
                        and state["id"]):
                    tool_calls_started.add(idx)
                    if on_tool_start:
                        on_tool_start(state["function"]["name"], state["id"])

            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]

        u = evt.get("usage")
        if u:
            usage["input_tokens"] = u.get("prompt_tokens", usage["input_tokens"])
            usage["output_tokens"] = u.get("completion_tokens", usage["output_tokens"])
            usage["reasoning_tokens"] = u.get("reasoning_tokens", usage["reasoning_tokens"])

    if error_payload:
        raise APIError(
            f"{error_payload.get('type','error')}: {error_payload.get('message','')}"
        )

    # A well-formed OpenAI-style stream always emits a finish_reason
    # ("stop"/"tool_calls"/"length"/...) on the final choices chunk. If we
    # exited the loop without ever seeing one, the connection ended before
    # the model was done — surface it so the agent can retry from scratch.
    # The `_user_cancelled` guard lets explicit cancels (Esc twice) bypass
    # retry; partial content is preserved in the returned message.
    if finish_reason is None and not _user_cancelled:
        raise StreamInterruptedError(
            "stream ended before the model emitted a finish_reason"
        )

    msg: dict[str, Any] = {"role": "assistant"}
    content_str = "".join(content_parts)
    if tool_calls:
        msg["content"] = content_str or None
        msg["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls.keys())]
    else:
        msg["content"] = content_str

    return {"message": msg, "finish_reason": finish_reason, "usage": usage}
