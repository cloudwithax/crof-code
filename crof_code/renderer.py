"""Renderer protocol — agent talks to the user only through this.

The agent never calls print() or input() directly. Instead it pushes events
into a Renderer, which decides whether they end up on stdout, in a Textual
widget, or anywhere else.

Two implementations live here:

  - `StdoutRenderer`  for `-p` oneshot and non-TTY runs (CI, pipes).
  - The Textual renderer lives in `crof_code.tui.renderer` so this module
    has no Textual dependency.
"""

from __future__ import annotations

import getpass
import sys
import threading
from abc import ABC, abstractmethod
from typing import Optional


class Renderer(ABC):
    """Sink for everything the agent wants to show or ask."""

    # ---------- streaming text from the model ----------

    @abstractmethod
    def on_assistant_text(self, delta: str) -> None:
        """A new chunk of assistant text arrived. Append it."""

    @abstractmethod
    def on_assistant_done(self) -> None:
        """The current assistant text block is complete (newline / flush)."""

    # ---------- tool execution ----------

    @abstractmethod
    def on_tool_call(self, name: str, preview: str, args: Optional[dict] = None) -> None:
        """A tool is about to run. Show its name and one-line arg preview.

        ``args`` is the parsed argument dict — used by the TUI to render a
        full expanded view on click. The stdout renderer ignores it.
        """

    @abstractmethod
    def on_tool_result(self, name: str, result: str) -> None:
        """Tool finished. Show a short result preview."""

    @abstractmethod
    def on_todos(self, todos: list, prev: Optional[list]) -> None:
        """Replace the todo panel with the new list."""

    # ---------- general messages ----------

    @abstractmethod
    def info(self, msg: str) -> None:
        """Informational line (slash-command output, status notes)."""

    @abstractmethod
    def error(self, msg: str) -> None:
        """Error line."""

    def on_turn_start(self) -> None:
        """Optional hook before agent.turn() begins its loop."""

    def on_turn_end(self) -> None:
        """Optional hook after agent.turn() finishes."""

    def on_usage_update(self, est_tokens: int, context_length: int) -> None:
        """Optional — called mid-stream when token counts change."""

    # ---------- blocking prompts ----------

    @abstractmethod
    def confirm(self, title: str, detail: str) -> bool:
        """Ask the user to approve a risky action."""

    def prompt_api_key(self) -> str:
        raise NotImplementedError

    def prompt_model_choice(self, models: list[dict], default: str) -> str:
        raise NotImplementedError

    def prompt_session_choice(self, summaries: list[dict], current_id: str) -> str | None:
        """Show a pickable list of saved sessions. Return the selected session id or None."""
        raise NotImplementedError

    # ---------- interrupt ----------

    def is_interrupted(self) -> bool:
        return False

    def clear_interrupt(self) -> None:
        pass


# ---------- stdout impl ----------

class StdoutRenderer(Renderer):
    """Plain stdout renderer — used for `-p` oneshot and non-interactive runs.

    Uses the same ANSI helpers as the old REPL so the output looks familiar.
    """

    def __init__(self, *, use_color: bool = True):
        from crof_code import ui

        self._ui = ui
        self._use_color = use_color
        self._printed_text = False
        self._interrupt = threading.Event()

    # ----- assistant text -----

    def on_assistant_text(self, delta: str) -> None:
        if not delta:
            return
        if not self._printed_text:
            self._ui.invalidate_panel()
            sys.stdout.write(f"\n{self._ui.C.CYAN}● {self._ui.C.RESET}")
            self._printed_text = True
        sys.stdout.write(delta)
        sys.stdout.flush()

    def on_assistant_done(self) -> None:
        if self._printed_text:
            sys.stdout.write("\n")
            sys.stdout.flush()
            self._printed_text = False

    # ----- tools -----

    def on_tool_call(self, name: str, preview: str, args: Optional[dict] = None) -> None:
        if self._printed_text:
            sys.stdout.write("\n")
            self._printed_text = False
        self._ui.invalidate_panel()
        print(self._ui.tool_call_header(name, preview))

    def on_tool_result(self, name: str, result: str) -> None:
        # For edit tools, print the full diff result (which contains ANSI colors)
        if name in ("edit", "multi_edit"):
            print(result)
        else:
            print(self._ui.tool_result_preview(result))

    def on_todos(self, todos: list, prev: Optional[list]) -> None:
        self._ui.print_todo_panel(todos, prev)

    # ----- messages -----

    def info(self, msg: str) -> None:
        if not msg:
            return
        print(msg)

    def error(self, msg: str) -> None:
        print(f"{self._ui.C.RED}● {msg}{self._ui.C.RESET}", file=sys.stderr)

    # ----- blocking prompts -----

    def confirm(self, title: str, detail: str) -> bool:
        C = self._ui.C
        print(f"\n{C.YELLOW}[!] confirm {title}{C.RESET}")
        print(f"  {C.DIM}{detail}{C.RESET}")
        try:
            ans = input("  proceed? [y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return False
        return ans in ("y", "yes")

    def prompt_api_key(self) -> str:
        return getpass.getpass(f"  {self._ui.C.BOLD}API key:{self._ui.C.RESET} ").strip()

    def prompt_model_choice(self, models: list[dict], default: str) -> str:
        # Defer to the existing onboarding picker — it already uses stdout
        # exclusively and gives a polished experience here.
        from crof_code.onboarding import _pick_from_stdin

        return _pick_from_stdin(models, default)

    def prompt_session_choice(self, summaries: list[dict], current_id: str) -> str | None:
        """Numbered interactive picker for saved sessions."""
        C = self._ui.C
        print(f"\n{C.BOLD}Saved sessions:{C.RESET}")
        for i, s in enumerate(summaries):
            marker = f"{C.GREEN} ← active{C.RESET}" if s["id"] == current_id else ""
            msgs = s["messages"]
            print(f"  {C.CYAN}[{i}]{C.RESET}  {s['date']}  {C.DIM}{s['model']}{C.RESET}  "
                  f"({msgs} msg{'s' if msgs != 1 else ''}){marker}")
            # Show a preview of the first user message
            preview = s.get("preview", "")
            if preview:
                print(f"        {C.DIM}{preview[:80]}{C.RESET}")
        print(f"  {C.CYAN}[q]{C.RESET}  cancel")
        try:
            ans = input("  pick: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return None
        if ans in ("q", "quit", ""):
            return None
        try:
            idx = int(ans)
            if 0 <= idx < len(summaries):
                return summaries[idx]["id"]
        except (ValueError, IndexError):
            pass
        return None

    # ----- interrupt -----

    def is_interrupted(self) -> bool:
        return self._interrupt.is_set()

    def clear_interrupt(self) -> None:
        self._interrupt.clear()

    def request_interrupt(self) -> None:
        self._interrupt.set()
