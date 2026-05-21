"""TextualRenderer: pushes agent events into the running Textual app.

The agent runs in a worker thread. Anything that touches the UI must use
`app.call_from_thread()`. Blocking prompts (confirm, API key, model picker)
go through modal screens; the worker blocks on a `threading.Event` while
the modal is open.
"""

from __future__ import annotations

import threading
from typing import Any, Optional

from crof_code.renderer import Renderer
from crof_code.tui.screens import ConfirmScreen, ModelPickerScreen, OnboardingScreen


class TextualRenderer(Renderer):
    def __init__(self, app):
        self._app = app
        self._interrupt = threading.Event()

    # ---------- streaming ----------

    def on_assistant_text(self, delta: str) -> None:
        if not delta:
            return
        self._app.call_from_thread(self._app.conv_log.append_assistant_delta, delta)

    def on_assistant_done(self) -> None:
        self._app.call_from_thread(self._app.conv_log.end_assistant)

    # ---------- tools ----------

    def on_tool_call(self, name: str, preview: str, args: Optional[dict] = None) -> None:
        self._app.call_from_thread(
            self._app.conv_log.append_tool_call, name, preview, args or {}
        )

    def on_tool_result(self, name: str, result: str) -> None:
        self._app.call_from_thread(self._app.conv_log.append_tool_result, name, result)

    def on_todos(self, todos: list, prev: Optional[list]) -> None:
        self._app.call_from_thread(self._app.todos_panel.update_todos, todos, prev)

    # ---------- messages ----------

    def info(self, msg: str) -> None:
        if not msg:
            return
        self._app.call_from_thread(self._app.conv_log.append_info, msg)

    def error(self, msg: str) -> None:
        self._app.call_from_thread(self._app.conv_log.append_error, msg)

    # ---------- turn lifecycle ----------

    def on_turn_start(self) -> None:
        self._app.call_from_thread(self._app.set_busy, True)

    def on_turn_end(self) -> None:
        self._app.call_from_thread(self._app.set_busy, False)
        self._app.call_from_thread(self._app.refresh_context_usage)

    def on_usage_update(self, est_tokens: int, context_length: int) -> None:
        self._app.call_from_thread(self._app.refresh_context_usage)

    # ---------- blocking prompts ----------

    def _push_modal(self, screen) -> Any:
        """Push a modal from a worker thread and block for its result."""
        done = threading.Event()
        result: list[Any] = [None]

        def callback(value):
            result[0] = value
            done.set()

        self._app.call_from_thread(self._app.push_screen, screen, callback)
        done.wait()
        return result[0]

    def confirm(self, title: str, detail: str) -> bool:
        return bool(self._push_modal(ConfirmScreen(title, detail)))

    def prompt_api_key(self) -> str:
        result = self._push_modal(OnboardingScreen())
        return result or ""

    def prompt_model_choice(self, models: list[dict], default: str) -> str:
        result = self._push_modal(ModelPickerScreen(models, default))
        return result or default

    def prompt_session_choice(self, summaries: list[dict], current_id: str) -> str | None:
        from crof_code.tui.screens import SessionPickerScreen
        return self._push_modal(SessionPickerScreen(summaries, current_id))

    # ---------- interrupt ----------

    def is_interrupted(self) -> bool:
        return self._interrupt.is_set()

    def clear_interrupt(self) -> None:
        self._interrupt.clear()

    def request_interrupt(self) -> None:
        self._interrupt.set()
