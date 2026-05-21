"""Custom Textual widgets for the crof code TUI."""

from __future__ import annotations

import json
from typing import Optional

from rich.console import RenderableType
from rich.markdown import Markdown
from rich.table import Table
from rich.text import Text
from dataclasses import dataclass

from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.events import Key
from textual.message import Message
from textual.reactive import reactive
from textual.widgets import Static, TextArea

from crof_code.tui.markdown_stream import balance as balance_markdown
from crof_code.ui import display_name as _display_tool_name

# Palette anchors — keep in sync with style.tcss $primary/$accent and
# app._BANNER_COLORS so accents, borders, and the logo read as one piece.
PURPLE = "#c084fc"
BLUE = "#60a5fa"

_THROBBER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")

_THINKING_MSGS = [
    "Thinking...",
    "Working...",
    "Looking...",
    "Considering...",
    "Pondering...",
    "Hmm...",
    "Crofing...",
    "Whositwhatsiting...",
    "Jibbertyflibberting...",
    "Blorping...",
    "Zorching...",
    "Flumoxxing...",
    "Wombleflipping...",
    "Snargling...",
    "Fribulating...",
    "Glorbinating...",
    "Splonkering...",
    "Wibblefrothing...",
    "Troggling...",
    "Blorfling...",
    "Tokenmaxxing...",
    "Thoughtmaxxing...",
    "Burning...",
    "Gigabraining...",
    "Hitting the woinky sploinky...",
    "Effecting...",
    "Wobbling...",
    "Burning the budget...",
    "Wasting requests...",
    "Considering Codex...",
    "Contacting the oracle...",
]


# ---------- conversation log ----------

class ConvLog(VerticalScroll):
    """The main conversation area. Mounts widgets per event.

    Streaming text updates a single `Static` (the "current assistant block")
    until `end_assistant()` is called, after which the next text delta starts
    a fresh widget. While streaming, the bullet indicator animates.
    """

    DEFAULT_CSS = ""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._cur_assistant: Optional[Static] = None
        self._cur_assistant_text: str = ""
        self._bullet_idx: int = 0
        self._bullet_timer = None
        # Waiting throbber: a standalone spinner mounted right after the user
        # message while we wait for the first assistant token. It gets replaced
        # by the real content widget when streaming starts.
        self._waiting_throbber: Optional[Static] = None
        self._waiting_timer = None
        self._waiting_msg_timer = None
        self._char_timer = None
        self._thinking_idx: int = 0
        self._char_reveal: int = 0
        # Queue of tool call blocks awaiting their results. In live streaming
        # each append_tool_call is followed immediately by append_tool_result,
        # so the queue depth is usually 0 or 1. During log rebuild many calls
        # may be queued before their results are consumed.
        self._tool_queue: list["ToolCallBlock"] = []

    # ---- helpers ----

    def _append(self, renderable) -> None:
        widget = Static(renderable, expand=True, markup=False)
        if self._waiting_throbber is not None:
            self.mount(widget, before=self._waiting_throbber)
        else:
            self.mount(widget)
        self.scroll_end(animate=False)

    def _append_markup(self, markup_text: str) -> None:
        """Like _append but lets Rich markup tags render."""
        widget = Static(Text.from_markup(markup_text), expand=True, markup=False)
        if self._waiting_throbber is not None:
            self.mount(widget, before=self._waiting_throbber)
        else:
            self.mount(widget)
        self.scroll_end(animate=False)

    # ---- public API ----

    def append_user(self, text: str, message_index: int = -1, *, start_waiting: bool = True) -> None:
        """Mount a clickable user-message widget.

        ``message_index`` is the index into ``session.messages`` so a click
        can revert/fork from that exact point. -1 means "not tracked".

        When ``start_waiting`` is True (default), a waiting throbber is mounted
        beneath the message. Pass ``start_waiting=False`` for log rebuilds.
        """
        self.end_assistant()
        widget = UserMessageBlock(text, message_index)
        if self._waiting_throbber is not None:
            self.mount(widget, before=self._waiting_throbber)
        else:
            self.mount(widget)
        self.scroll_end(animate=False)
        if start_waiting:
            self.start_waiting()

    # ---- waiting throbber (shown after user message before first token) ----

    def start_waiting(self) -> None:
        """Mount a standalone animated throbber below the last message."""
        self._stop_waiting()
        self._bullet_idx = 0
        self._thinking_idx = 0
        self._char_reveal = 0
        self._waiting_throbber = Static(self._render_waiting(), expand=True, markup=False)
        self.mount(self._waiting_throbber)
        self.scroll_end(animate=False)
        self._waiting_timer = self.set_interval(0.1, self._tick_waiting)
        self._waiting_msg_timer = self.set_interval(5, self._tick_thinking_msg)
        self._char_timer = self.set_interval(0.06, self._tick_char)

    def _stop_waiting(self) -> None:
        if self._char_timer is not None:
            self._char_timer.stop()
            self._char_timer = None
        if self._waiting_msg_timer is not None:
            self._waiting_msg_timer.stop()
            self._waiting_msg_timer = None
        if self._waiting_timer is not None:
            self._waiting_timer.stop()
            self._waiting_timer = None
        if self._waiting_throbber is not None:
            try:
                self._waiting_throbber.remove()
            except Exception:
                pass
            self._waiting_throbber = None

    def _tick_waiting(self) -> None:
        self._bullet_idx = (self._bullet_idx + 1) % len(_THROBBER_FRAMES)
        if self._waiting_throbber is not None:
            self._waiting_throbber.update(self._render_waiting())

    def _tick_thinking_msg(self) -> None:
        self._thinking_idx = (self._thinking_idx + 1) % len(_THINKING_MSGS)
        self._char_reveal = 0
        if self._waiting_throbber is not None:
            self._waiting_throbber.update(self._render_waiting())

    def _tick_char(self) -> None:
        msg = _THINKING_MSGS[self._thinking_idx]
        if self._char_reveal < len(msg):
            self._char_reveal += 1
            if self._waiting_throbber is not None:
                self._waiting_throbber.update(self._render_waiting())

    def _render_waiting(self) -> Text:
        frame = _THROBBER_FRAMES[self._bullet_idx]
        msg = _THINKING_MSGS[self._thinking_idx]
        shown = msg[: self._char_reveal]
        t = Text()
        t.append(f"  {frame} {shown}", style="dim italic")
        return t

    def start_assistant(self) -> None:
        """Open a new assistant text block (idempotent) and start bullet animation."""
        # Remove the waiting throbber first — we now have real content.
        self._stop_waiting()
        self._stop_bullet()
        if self._cur_assistant is None:
            self._cur_assistant_text = ""
            self._cur_assistant = Static(self._render_assistant(""), expand=True, markup=False)
            self.mount(self._cur_assistant)
            self.scroll_end(animate=False)
        self._bullet_idx = 0
        self._bullet_timer = self.set_interval(0.1, self._tick_bullet)

    def _stop_bullet(self) -> None:
        if self._bullet_timer is not None:
            self._bullet_timer.stop()
            self._bullet_timer = None

    def _tick_bullet(self) -> None:
        self._bullet_idx = (self._bullet_idx + 1) % len(_THROBBER_FRAMES)
        if self._cur_assistant is not None:
            self._cur_assistant.update(self._render_assistant(self._cur_assistant_text))

    def append_assistant_delta(self, delta: str) -> None:
        if self._cur_assistant is None:
            self.start_assistant()
        self._cur_assistant_text += delta
        if self._cur_assistant is not None:
            self._cur_assistant.update(self._render_assistant(self._cur_assistant_text))
        self.scroll_end(animate=False)

    def end_assistant(self) -> None:
        # Final repaint without the streaming balancer so the text matches
        # what the model actually produced.
        # NOTE: intentionally NOT calling _stop_waiting() here — the waiting
        # throbber persists through tool calls and is only removed when the
        # first text token arrives (start_assistant) or on explicit terminal
        # messages (append_info, append_error).
        self._stop_bullet()
        if self._cur_assistant is not None and self._cur_assistant_text:
            self._cur_assistant.update(self._render_assistant(self._cur_assistant_text, final=True))
        self._cur_assistant = None
        self._cur_assistant_text = ""

    def _render_assistant(self, text: str, *, final: bool = False) -> RenderableType:
        """Live-balance markdown so unfinished tokens close mid-stream.

        Layout uses a two-column grid: column 0 is the animated bullet
        (vertically aligned to the top), column 1 is the markdown body.
        """
        if final:
            bullet = Text("●", style=f"bold {BLUE}")
        else:
            frame = _THROBBER_FRAMES[self._bullet_idx]
            bullet = Text(frame, style=f"bold {BLUE}")
        if not text:
            return bullet

        body_src = text if final else balance_markdown(text)
        try:
            body: RenderableType = Markdown(body_src)
        except Exception:
            body = Text(body_src)

        grid = Table.grid(padding=(0, 1, 0, 0))
        grid.add_column(no_wrap=True, vertical="top")
        grid.add_column(overflow="fold")
        grid.add_row(bullet, body)
        return grid

    def append_tool_call(self, name: str, preview: str, args: Optional[dict] = None) -> None:
        self.end_assistant()
        block = ToolCallBlock(name, preview, args or {})
        if self._waiting_throbber is not None:
            self.mount(block, before=self._waiting_throbber)
        else:
            self.mount(block)
        self.scroll_end(animate=False)
        self._tool_queue.append(block)

    def append_tool_result(self, name: str, result: str) -> None:
        if self._tool_queue:
            block = self._tool_queue.pop(0)
            block.attach_result(result or "")
            self.scroll_end(animate=False)
            return
        # Fallback: pair lost (shouldn't happen). Mount a standalone result.
        lines = (result or "").splitlines() or [""]
        head = lines[0][:120]
        if len(lines[0]) > 120:
            head += "…"
        extra = f"  (+{len(lines) - 1} lines)" if len(lines) > 1 else ""
        t = Text()
        t.append("  ↳ ", style="dim")
        t.append(head, style="dim")
        t.append(extra, style="dim")
        self._append(t)

    def append_info(self, msg: str) -> None:
        """Render a slash-command / info line.

        Accepts either ANSI-escaped strings (from `commands.py`, which uses
        the `ui.C` ANSI constants) or Rich markup (from `app.py` welcome
        lines). The two never overlap, so we sniff for an ESC byte.
        """
        self._stop_waiting()
        self.end_assistant()
        if not msg:
            return
        try:
            if "\x1b[" in msg:
                t = Text.from_ansi(msg)
            else:
                t = Text.from_markup(msg)
        except Exception:
            t = Text(msg)
        self._append(t)

    def append_error(self, msg: str) -> None:
        self._stop_waiting()
        self.end_assistant()
        t = Text()
        t.append("● ", style="bold red")
        t.append(msg, style="red")
        self._append(t)


# ---------- tool call (clickable, expandable) ----------

class ToolCallBlock(Static):
    """One tool invocation rendered as a single click-to-expand block.

    Collapsed view (default):
        ▶ name(preview)
          ↳ first_line[:120]…  (+N lines)

    Expanded view (after click):
        ▼ name(preview)
            args:
              {pretty JSON}
            result:
              {full text}
    """

    DEFAULT_CSS = ""

    def __init__(self, name: str, preview: str, args: dict):
        # Prefix with _tc_ — DOMNode.__init__ owns self._name and would clobber it.
        self._tc_name = name
        self._tc_preview = (preview or "").replace("\n", " ")
        self._tc_args = args or {}
        self._tc_result: Optional[str] = None
        self._tc_expanded: bool = False
        # Pre-render the initial body so we can pass it as the Static's
        # content — calling .update() before mount needs an active app.
        super().__init__(self._render_collapsed(), expand=True, markup=False)

    def attach_result(self, result: str) -> None:
        self._tc_result = result
        self._repaint()

    def on_click(self) -> None:
        self._tc_expanded = not self._tc_expanded
        self._repaint()

    def _header(self) -> Text:
        chevron = "▼" if self._tc_expanded else "▶"
        preview = self._tc_preview
        if not self._tc_expanded and len(preview) > 80:
            preview = preview[:80] + "…"
        t = Text()
        t.append(f"{chevron} ", style="bold green")
        t.append(_display_tool_name(self._tc_name), style="bold")
        if preview:
            t.append(f"({preview})", style="dim")
        return t

    def _repaint(self) -> None:
        if not self._tc_expanded:
            self.update(self._render_collapsed())
        else:
            self.update(self._render_expanded())

    def _render_collapsed(self) -> Text:
        t = self._header()
        if self._tc_result is not None:
            result_str = self._tc_result
            # If result has a diff section, show a compact diff summary
            if "\x1b[" in result_str and "── diff ──" in result_str:
                # Count added/removed lines
                added = result_str.count("\n\033[32m+")
                removed = result_str.count("\n\033[31m-")
                parts = []
                if added:
                    parts.append(f"+{added}")
                if removed:
                    parts.append(f"-{removed}")
                summary = f"  diff: {', '.join(parts)}" if parts else "  diff"
                t.append(f"\n  ↳ ", style="dim")
                t.append(summary, style="dim")
            else:
                lines = result_str.splitlines() or [""]
                head = lines[0][:120]
                if len(lines[0]) > 120:
                    head += "…"
                extra = f"  (+{len(lines) - 1} lines)" if len(lines) > 1 else ""
                t.append("\n  ↳ ", style="dim")
                t.append(head, style="dim")
                t.append(extra, style="dim")
        return t

    def _render_expanded(self) -> Text:
        t = self._header()
        if self._tc_args:
            try:
                args_str = json.dumps(self._tc_args, indent=2, ensure_ascii=False)
            except (TypeError, ValueError):
                args_str = str(self._tc_args)
            t.append("\n  args:", style="dim")
            for ln in args_str.splitlines():
                t.append(f"\n    {ln}", style="cyan")
        if self._tc_result is None:
            t.append("\n  ↳ ", style="dim")
            t.append("(running…)", style="dim italic")
        else:
            # Check if result contains ANSI-colored diff section
            result_str = self._tc_result
            if "\x1b[" in result_str:
                # Has ANSI codes — split at the diff marker if present
                if "── diff ──" in result_str:
                    parts = result_str.split("── diff ──", 1)
                    summary = parts[0]
                    diff_part = "── diff ──" + parts[1]
                    t.append("\n  result:", style="dim")
                    for ln in summary.splitlines():
                        t.append(f"\n    {ln}")
                    # Render diff section with ANSI color support
                    try:
                        diff_text = Text.from_ansi(diff_part)
                        t.append_text(diff_text)
                    except Exception:
                        for ln in diff_part.splitlines():
                            t.append(f"\n    {ln}")
                else:
                    # Generic ANSI result — try rendering as-is
                    t.append("\n  result:", style="dim")
                    try:
                        ansi_text = Text.from_ansi(result_str)
                        t.append_text(ansi_text)
                    except Exception:
                        for ln in result_str.splitlines():
                            t.append(f"\n    {ln}")
            else:
                t.append("\n  result:", style="dim")
                for ln in (result_str.splitlines() or [""]):
                    t.append(f"\n    {ln}")
        return t


# ---------- clickable user message ----------

class UserMessageBlock(Static):
    """A user-sent message rendered as a single click-to-act block.

    Click → app pushes a MessageActionScreen modal with Revert / Fork.
    The widget itself carries the message index so the app knows which
    point in the session to act on.
    """

    DEFAULT_CSS = ""

    def __init__(self, text: str, message_index: int):
        self._um_text = text
        self._um_index = message_index
        # NOTE: do NOT name this method `_render` — Widget._render is a
        # reserved internal hook; overriding it makes the layout pull a raw
        # Rich Text out and crash with `Text has no get_height`.
        super().__init__(self._um_make_text(), expand=True, markup=False)

    @property
    def message_index(self) -> int:
        return self._um_index

    def _um_make_text(self) -> Text:
        t = Text()
        t.append("❯ ", style=f"bold {BLUE}")
        t.append(self._um_text)
        return t

    def on_click(self) -> None:
        if self._um_index < 0:
            return
        # Defer to the app — it owns the agent + screen stack.
        getattr(self.app, "open_message_actions", lambda _i: None)(self._um_index)


# ---------- todos sidebar ----------

class TodosPanel(VerticalScroll):
    """Sidebar showing the current todo list with status icons + progress."""

    _ICONS = {"pending": "○", "in_progress": "◐", "completed": "●"}
    _STYLES = {"pending": "dim", "in_progress": "bold yellow", "completed": "green"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._header = Static(Text("todos", style="bold"))
        self._summary = Static(Text("(none yet)", style="dim"))
        self._items_widget = Static(Text(""))

    def on_mount(self) -> None:
        self.mount(self._header)
        self.mount(self._summary)
        self.mount(self._items_widget)

    def update_todos(self, todos: list, prev: Optional[list] = None) -> None:
        if not todos:
            self._summary.update(Text("(none)", style="dim"))
            self._items_widget.update(Text(""))
            return

        done = sum(1 for t in todos if t.get("status") == "completed")
        total = len(todos)
        pct = int(100 * done / total) if total else 0

        bar_width = 20
        filled = bar_width * done // total if total else 0
        bar = Text()
        bar.append("█" * filled, style="green")
        bar.append("░" * (bar_width - filled), style="dim")
        bar.append(f"  {done}/{total} ", style="bold")
        bar.append(f"({pct}%)", style="dim")
        self._summary.update(bar)

        rows = Text()
        for t in todos:
            status = t.get("status", "pending")
            icon = self._ICONS.get(status, "?")
            style = self._STYLES.get(status, "")
            content = t.get("content", "")
            if status == "completed":
                content_style = "dim"
            elif status == "in_progress":
                content_style = "bold"
            else:
                content_style = ""
            rows.append(f"{icon} ", style=style)
            rows.append(f"{content}\n", style=content_style)
        self._items_widget.update(rows)


# ---------- command autocomplete ----------

def _get_canonical_cmds() -> list[tuple[str, str]]:
    """Return (command_name, description) for each canonical command, sorted."""
    from crof_code.commands import COMMANDS, COMMAND_DESCRIPTIONS

    seen: set = set()
    out: list[tuple[str, str]] = []
    for key, handler in COMMANDS.items():
        if handler not in seen:
            seen.add(handler)
            desc = COMMAND_DESCRIPTIONS.get(key, "")
            out.append((key, desc))
    out.sort(key=lambda x: x[0])
    return out


class CommandAutocomplete(Static):
    """Dropdown above the input bar that shows matching /-commands as the user types.

    Up/Down arrows navigate the selection; Enter fills & submits the selected command.
    """

    ALL_COMMANDS: list[tuple[str, str]] = _get_canonical_cmds()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._query = ""
        self._matches: list[tuple[str, str]] = []
        self._selected: int = 0
        self.display = False

    # ---- public ----

    def filter(self, query: str) -> None:
        """Filter commands by `query` (with leading /) and redraw."""
        self._query = query
        if not query.startswith("/"):
            self.display = False
            return
        prefix = query[1:].lower()
        matches = [(c, d) for c, d in self.ALL_COMMANDS if prefix in c[1:].lower()]
        self._matches = matches
        self._selected = 0
        self._redraw()
        self.display = bool(query.startswith("/"))

    @property
    def is_visible(self) -> bool:
        return self.display and bool(self._matches)

    def select_prev(self) -> None:
        if not self._matches:
            return
        self._selected = max(0, self._selected - 1)
        self._redraw()

    def select_next(self) -> None:
        if not self._matches:
            return
        self._selected = min(len(self._matches) - 1, self._selected + 1)
        self._redraw()

    def active_command(self) -> str | None:
        """Return the currently selected command name, or None if nothing matched."""
        if self._matches and 0 <= self._selected < len(self._matches):
            return self._matches[self._selected][0]
        return None

    # ---- internals ----

    def _redraw(self) -> None:
        if not self._matches:
            t = Text()
            t.append("  no commands found", style="dim italic")
            self.update(t)
            return
        t = Text()
        for i, (cmd, desc) in enumerate(self._matches):
            if i > 0:
                t.append("\n")
            if i == self._selected:
                # Highlighted row
                t.append("▸ ", style="bold")
                t.append(cmd, style="bold")
                if desc:
                    t.append("  ", style="bold")
                    t.append(desc, style="bold")
            else:
                t.append("  ", style="dim")
                t.append(cmd, style="")
                if desc:
                    t.append("  ", style="dim")
                    t.append(desc, style="dim")
        self.update(t)


# ---------- status footer ----------

class StatusFooter(Static):
    """One-line status: mode, model, MCP, context usage, request quota, animated throbber."""

    plan_mode: reactive[bool] = reactive(False)
    yolo: reactive[bool] = reactive(False)
    model: reactive[str] = reactive("")
    mcp_running: reactive[int] = reactive(0)
    mcp_failed: reactive[int] = reactive(0)
    busy: reactive[bool] = reactive(False)
    context_tokens: reactive[int] = reactive(0)
    context_length: reactive[int] = reactive(0)
    requests_usable: reactive[float] = reactive(0.0)
    requests_plan: reactive[float] = reactive(0.0)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._throbber_idx: int = 0
        self._throbber_timer = None

    def watch_busy(self, busy: bool) -> None:
        if busy:
            self._throbber_idx = 0
            self._throbber_timer = self.set_interval(0.08, self._tick_throbber)
        elif self._throbber_timer is not None:
            self._throbber_timer.stop()
            self._throbber_timer = None

    def _tick_throbber(self) -> None:
        self._throbber_idx = (self._throbber_idx + 1) % len(_THROBBER_FRAMES)
        self.refresh()

    def render(self) -> Text:
        t = Text()
        if self.busy:
            frame = _THROBBER_FRAMES[self._throbber_idx]
            t.append(f" {frame}  working ", style="bold yellow")
        else:
            t.append("● ready ", style="green")
        if self.plan_mode:
            t.append("⊟ PLAN ", style=f"bold {PURPLE}")
        if self.yolo:
            t.append("[!] YOLO ", style="bold red")
        if self.model:
            t.append(f"· {self.model} ", style="dim")
        if self.mcp_running or self.mcp_failed:
            t.append("· mcp: ", style="dim")
            if self.mcp_running:
                t.append(f"{self.mcp_running} ", style="green")
            if self.mcp_failed:
                t.append(f"{self.mcp_failed} failed ", style="red")
        # Context usage
        if self.context_length:
            pct = int(100 * self.context_tokens / self.context_length)
            t.append(f"· ~{self.context_tokens:,} / {self.context_length:,} tok ({pct}%) ", style="dim")
        elif self.context_tokens:
            t.append(f"· ~{self.context_tokens:,} tok ", style="dim")
        # Request quota (only if the key has a subscription plan)
        if self.requests_plan > 0:
            used = max(self.requests_plan - self.requests_usable, 0)
            pct = int(100 * used / self.requests_plan)
            t.append(f"· {used:g}/{self.requests_plan:g} req ({pct}%) ", style="dim")
        t.append("· F1 help · Tab plan · Ctrl+C quit", style="dim")
        return t


# ---------- input bar ----------

class InputBar(TextArea):
    """The user input box — multi-line, soft-wrapped.

    Adds:
      - Enter submits the message
      - Shift+Enter inserts a newline
      - Tab toggles plan mode (when buffer is empty)
      - Up/Down: when autocomplete visible, navigate list;
        else when on first/last line, navigate history
      - Escape: dismiss autocomplete
    """

    BINDINGS: list[Binding] = []

    @dataclass
    class Submitted(Message):
        """Posted when Enter is pressed."""

        text_area: InputBar
        value: str

        @property
        def control(self) -> InputBar:
            return self.text_area

    def _autocomplete(self) -> CommandAutocomplete:
        from crof_code.tui.widgets import CommandAutocomplete

        return self.app.query_one(CommandAutocomplete)

    def __init__(self, *args, **kwargs):
        super().__init__(
            *args,
            soft_wrap=True,
            show_line_numbers=False,
            highlight_cursor_line=False,
            tab_behavior="focus",
            **kwargs,
        )
        self._history: list[str] = []
        self._history_idx: Optional[int] = None
        self._pending_draft: str = ""

    @property
    def value(self) -> str:
        """Alias for .text — matches Input API."""
        return self.text

    @value.setter
    def value(self, v: str) -> None:
        self.load_text(v)

    @property
    def cursor_position(self) -> int:
        """Alias for linear cursor position — matches Input API."""
        loc = self.cursor_location  # (col, row)
        return loc[0] + sum(
            len(self.get_line(r).plain) + 1 for r in range(loc[1])
        )

    @cursor_position.setter
    def cursor_position(self, pos: int) -> None:
        """Set cursor from linear position (approximate for multi-line)."""
        y = 0
        last_line = self.document.line_count - 1
        while y < self.document.line_count:
            line_len = len(self.get_line(y).plain)
            if y < last_line:
                line_len += 1  # newline
            if pos <= line_len:
                self.move_cursor((pos, y))
                return
            pos -= line_len
            y += 1
        self.move_cursor((0, last_line))

    # ---- history ----

    def remember(self, text: str) -> None:
        text = text.strip()
        if not text:
            return
        if self._history and self._history[-1] == text:
            return
        self._history.append(text)
        if len(self._history) > 500:
            self._history = self._history[-500:]
        self._history_idx = None
        self._pending_draft = ""

    def _history_prev(self) -> None:
        if not self._history:
            return
        if self._history_idx is None:
            self._pending_draft = self.value
            self._history_idx = len(self._history) - 1
        elif self._history_idx > 0:
            self._history_idx -= 1
        else:
            return
        self.value = self._history[self._history_idx]
        self.move_cursor((len(self._history[self._history_idx]), 0))

    def _history_next(self) -> None:
        if self._history_idx is None:
            return
        if self._history_idx < len(self._history) - 1:
            self._history_idx += 1
            self.value = self._history[self._history_idx]
        else:
            self._history_idx = None
            self.value = self._pending_draft
        self.move_cursor((len(self.value), 0))

    # ---- autocomplete filtering ----

    def _filter_autocomplete(self) -> None:
        """Notify the autocomplete dropdown of the current text."""
        ac = self._autocomplete()
        ac.filter(self.text)

    # ---- key handling ----

    async def _on_key(self, event: Key) -> None:
        key = event.key

        # Ctrl+E / Ctrl+I: improve / enhance the current input text
        if key in ("ctrl+e", "ctrl+i"):
            event.stop()
            event.prevent_default()
            text = self.text.strip()
            if not text:
                return
            self.load_text("")
            from crof_code.commands import _pending_text_to_enhance
            _pending_text_to_enhance[0] = text
            await self.app.run_action("enhance_prompt")
            return

        # Tab toggles plan when buffer is empty
        if key == "tab" and not self.text.strip():
            event.stop()
            event.prevent_default()
            await self.app.run_action("toggle_plan")
            return

        # Escape dismisses autocomplete
        if key == "escape":
            ac = self._autocomplete()
            if ac.display:
                ac.display = False
                event.stop()
                event.prevent_default()
                return

        # Up: autocomplete navigation, or history on first line
        if key == "up":
            ac = self._autocomplete()
            if ac.is_visible:
                event.stop()
                event.prevent_default()
                ac.select_prev()
                return
            if self.cursor_location.y == 0:
                event.stop()
                event.prevent_default()
                self._history_prev()
                return
            await super()._on_key(event)
            return

        # Down: autocomplete navigation, or history on last line
        if key == "down":
            ac = self._autocomplete()
            if ac.is_visible:
                event.stop()
                event.prevent_default()
                ac.select_next()
                return
            if self.cursor_location.y >= self.document.line_count - 1:
                event.stop()
                event.prevent_default()
                self._history_next()
                return
            await super()._on_key(event)
            return

        # Shift+Enter: insert newline
        if key == "shift+enter":
            event.stop()
            event.prevent_default()
            start, end = self.selection
            self._replace_via_keyboard("\n", start, end)
            return

        # Enter: submit
        if key == "enter":
            event.stop()
            event.prevent_default()
            self._submit()
            return

        # All other keys: TextArea handles them, Changed event fires -> autocomplete filters
        await super()._on_key(event)

    def _submit(self) -> None:
        """Post a Submitted message with the current text and clear the input."""
        text = self.text
        if not text.strip():
            return
        self.post_message(self.Submitted(self, text))
        self.load_text("")
        self._filter_autocomplete()
