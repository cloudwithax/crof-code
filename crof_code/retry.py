"""Resilient retry with exponential backoff, inspired by pi-retry.

Strategy:
  - Exponential backoff: 2s -> 4s -> 8s -> 16s -> 32s -> 60s (capped)
  - Indefinite retries for transient errors (no maximum)
  - Permanent errors (wrong API key, missing model, etc.) skip retry
  - Surfaces retry status to the user via the renderer
"""

from __future__ import annotations

import json
import time
from typing import Iterator, Optional

from crof_code.config import Config
from crof_code.renderer import Renderer

# ---------- backoff ----------

BASE_DELAY = 2.0
MAX_DELAY = 60.0
MULTIPLIER = 2.0


def _backoff(attempt: int) -> float:
    """Return the delay in seconds for the given attempt number (0-based)."""
    delay = BASE_DELAY * (MULTIPLIER ** attempt)
    return min(delay, MAX_DELAY)


# ---------- error classification ----------

_PERMANENT_PATTERNS = (
    "invalid x-api-key",
    "invalid api key",
    "api key not found",
    "missing api key",
    "unauthorized",
    "forbidden",
    "model not found",
    "model_not_found",
    "unsupported model",
    "invalid model",
    "bad request",
    "invalid_request_error",
)


def _is_permanent(body: str) -> bool:
    lowered = body.lower()
    for pattern in _PERMANENT_PATTERNS:
        if pattern in lowered:
            return True
    return False


class PermanentError(Exception):
    """A provider error that cannot be recovered by retrying."""


# ---------- retry state ----------

_retry_state: dict = {"attempt": 0, "last_error": ""}


def reset_state() -> None:
    _retry_state["attempt"] = 0
    _retry_state["last_error"] = ""


def retry_status() -> str:
    """Return a one-line status string (empty if no retries have happened)."""
    if _retry_state["attempt"] == 0:
        return ""
    return f"[!] retry #{_retry_state['attempt']} -- {_retry_state['last_error'][:60]}"


# ---------- public API ----------


def stream_with_retry(
    cfg: Config,
    messages: list,
    system: str,
    tools: list,
    renderer: Optional[Renderer] = None,
) -> Iterator[dict]:
    """Like ``api.stream()`` but retries transient connection failures.

    Surfaces retry status via *renderer* (if provided).  Raises
    ``PermanentError`` on non-recoverable failures.
    """
    from crof_code import api as api_mod

    reset_state()
    while True:
        try:
            resp = api_mod.open_request(cfg, messages, system, tools, stream=True)
        except api_mod.APIError as exc:
            body = str(exc)
            _retry_state["last_error"] = body
            if _is_permanent(body):
                raise PermanentError(body) from None
            delay = _backoff(_retry_state["attempt"])
            _retry_state["attempt"] += 1
            if renderer:
                renderer.info(f"● API error, retrying in {delay:.0f}s "
                              f"(attempt #{_retry_state['attempt']}): {exc}")
            time.sleep(delay)
            continue
        # Success — set current_response for cancel_stream support,
        # then stream events.
        api_mod._current_response = resp
        yield from api_mod.iter_events(resp)
        return


def call_with_retry(
    cfg: Config,
    messages: list,
    system: str,
    tools: list,
    renderer: Optional[Renderer] = None,
) -> dict:
    """Like ``api.call()`` but retries transient failures with exponential
    backoff.  Raises ``PermanentError`` on non-recoverable failures."""
    from crof_code import api as api_mod

    reset_state()
    while True:
        try:
            resp = api_mod.open_request(cfg, messages, system, tools, stream=False)
            return json.loads(resp.read())
        except api_mod.APIError as exc:
            body = str(exc)
            _retry_state["last_error"] = body
            if _is_permanent(body):
                raise PermanentError(body) from None
            delay = _backoff(_retry_state["attempt"])
            _retry_state["attempt"] += 1
            if renderer:
                renderer.info(f"● API error, retrying in {delay:.0f}s "
                              f"(attempt #{_retry_state['attempt']}): {exc}")
            time.sleep(delay)
