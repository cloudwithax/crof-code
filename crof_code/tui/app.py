"""CrofApp — the Textual application root.

Layout:

    Horizontal(
        ConvLog,
        TodosPanel,
    )
    Vertical(
        CommandAutocomplete,
        InputBar,
    )
    StatusFooter
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import TextArea

from crof_code import api
from crof_code.agent import Agent
from crof_code.commands import (
    _pending_improved_text,
    _pending_text_to_enhance,
    dispatch,
    is_command,
)
from crof_code.tui.renderer import TextualRenderer
from crof_code.tui.screens import HelpScreen, MessageActionScreen
from crof_code.tui.widgets import (
    BLUE,
    PURPLE,
    CommandAutocomplete,
    ConvLog,
    InputBar,
    StatusFooter,
    TodosPanel,
)


# Startup banner — "crof code" in ANSI Shadow, vertical purple→blue gradient
# to match the crof.ai logo. Rendered once into the conversation log.
_BANNER_LINES = (
    " ██████╗██████╗  ██████╗ ███████╗     ██████╗ ██████╗ ██████╗ ███████╗",
    "██╔════╝██╔══██╗██╔═══██╗██╔════╝    ██╔════╝██╔═══██╗██╔══██╗██╔════╝",
    "██║     ██████╔╝██║   ██║█████╗      ██║     ██║   ██║██║  ██║█████╗  ",
    "██║     ██╔══██╗██║   ██║██╔══╝      ██║     ██║   ██║██║  ██║██╔══╝  ",
    "╚██████╗██║  ██║╚██████╔╝██║         ╚██████╗╚██████╔╝██████╔╝███████╗",
    " ╚═════╝╚═╝  ╚═╝ ╚═════╝ ╚═╝          ╚═════╝ ╚═════╝ ╚═════╝ ╚══════╝",
)
_BANNER_COLORS = ("#c084fc", "#ac8bfb", "#9892fa", "#8499f9", "#70a0f9", "#60a5fa")
_BANNER = "\n" + "\n".join(
    f"[bold {c}]{line}[/]" for c, line in zip(_BANNER_COLORS, _BANNER_LINES)
)


class CrofApp(App):
    CSS_PATH = "style.tcss"

    BINDINGS = [
        Binding("escape", "interrupt", "Interrupt", priority=True),
        Binding("ctrl+c", "quit", "Quit", priority=True),
        Binding("ctrl+d", "quit", "Quit", priority=True, show=False),
        Binding("ctrl+l", "clear_log", "Clear log"),
        Binding("f1", "help", "Help"),
        Binding("question_mark", "help", "Help", show=False),
    ]

    def __init__(
        self,
        cfg,
        cwd: Path,
        mcp,
        *,
        yolo: bool = False,
        plan: bool = False,
        resume_id: Optional[str] = None,
    ):
        super().__init__()
        self.cfg = cfg
        self.cwd = cwd
        self.mcp = mcp
        self._init_yolo = yolo
        self._init_plan = plan
        self._resume_id = resume_id

        # Filled in on_mount.
        self.renderer: Optional[TextualRenderer] = None
        self.agent: Optional[Agent] = None
        self._conv_log: Optional[ConvLog] = None
        self._todos_panel: Optional[TodosPanel] = None
        self._input_bar: Optional[InputBar] = None
        self._footer: Optional[StatusFooter] = None
        self._autocomplete: Optional[CommandAutocomplete] = None
        self._busy: bool = False

    # ---------- compose ----------

    def compose(self) -> ComposeResult:
        with Horizontal(id="main"):
            yield ConvLog(id="conv")
            yield TodosPanel(id="todos")
        with Vertical(id="input-row"):
            yield CommandAutocomplete(id="autocomplete")
            yield InputBar(placeholder="Type a message or /help …", id="input")
        yield StatusFooter(id="footer")

    # ---------- mount ----------

    def on_mount(self) -> None:
        self._conv_log = self.query_one("#conv", ConvLog)
        self._todos_panel = self.query_one("#todos", TodosPanel)
        self._input_bar = self.query_one("#input", InputBar)
        self._footer = self.query_one("#footer", StatusFooter)
        self._autocomplete = self.query_one("#autocomplete", CommandAutocomplete)

        self.renderer = TextualRenderer(self)
        self.agent = Agent(self.cfg, self.cwd, self.renderer, mcp=self.mcp)
        if self._init_yolo:
            self.agent.ctx.yolo = True
        if self._init_plan:
            self.agent.ctx.plan_mode = True

        # Resume previous session if requested.
        resume_ok = True
        if self._resume_id:
            from crof_code.session import Session

            try:
                self.agent.session = Session.load(self._resume_id)
                self.agent._load_model_info()
            except FileNotFoundError:
                resume_ok = False
                self._conv_log.append_error(f"session not found: {self._resume_id}")

        # Replay past messages into the conversation log (skip on load failure).
        if resume_ok:
            self.rebuild_log()

        # Initial UI state.
        self._footer.model = self.cfg.model
        self._footer.plan_mode = self.agent.ctx.plan_mode
        self._footer.yolo = self.agent.ctx.yolo
        running = sum(1 for s in self.mcp.servers.values() if s.running)
        failed = sum(1 for s in self.mcp.servers.values() if not s.running)
        self._footer.mcp_running = running
        self._footer.mcp_failed = failed
        self.refresh_context_usage()
        self.refresh_usage_quota()

        # Welcome banner in the log.
        self._conv_log.append_info(_BANNER)
        if self._resume_id:
            self._conv_log.append_info(
                f"[dim]● resumed session {self._resume_id} "
                f"({len(self.agent.session.messages)} messages)[/]"
            )
        self._conv_log.append_info(
            f"[dim]model: {self.cfg.model}  ·  cwd: {self.cwd}[/]"
        )
        if self.agent.ctx.yolo:
            self._conv_log.append_info("[red bold]● YOLO mode — risky commands run without confirmation.[/]")
        if self.agent.ctx.plan_mode:
            self._conv_log.append_info(f"[bold {PURPLE}]● PLAN mode — write/edit/bash disabled. Tab to toggle.[/]")
        if self.mcp.servers or self.mcp.config_errors:
            self._conv_log.append_info(
                f"[dim]● mcp: {running} running, {failed} failed  (/mcp list){'[/]'}"
            )
        self._conv_log.append_info("[dim]Type /help for commands. Tab toggles plan. F1 for keys.[/]")

        self._input_bar.focus()

    # ---------- accessor properties for the renderer ----------

    @property
    def conv_log(self) -> ConvLog:
        assert self._conv_log is not None
        return self._conv_log

    @property
    def todos_panel(self) -> TodosPanel:
        assert self._todos_panel is not None
        return self._todos_panel

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        if self._footer is not None:
            self._footer.busy = busy

    def refresh_context_usage(self) -> None:
        if self.agent is None or self._footer is None:
            return
        s = self.agent.session
        self._footer.context_tokens = s.estimated_tokens()
        self._footer.context_length = s.context_length

    def refresh_usage_quota(self) -> None:
        """Fetch the live subscription quota from crof.ai and push to the footer.

        If the call fails (no subscription, network error) we silently leave
        the footer's quota fields at 0, which hides the quota display.
        """
        if self._footer is None:
            return
        try:
            data = api.get_usage(self.cfg)
        except (api.APIError, Exception):
            self._footer.requests_plan = 0.0
            self._footer.requests_usable = 0.0
            return
        self._footer.requests_plan = data.get("requests_plan", 0.0) or 0.0
        self._footer.requests_usable = data.get("usable_requests", 0.0) or 0.0

    # ---------- autocomplete ----------

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        if event.text_area.id != "input":
            return
        if self._autocomplete is not None:
            self._autocomplete.filter(event.text_area.text)

    # ---------- input submission ----------

    def on_input_bar_submitted(self, event: InputBar.Submitted) -> None:
        line = event.value.strip()
        if not line:
            return

        # If autocomplete has a selection, use that command instead.
        if self._autocomplete is not None and self._autocomplete.is_visible:
            selected = self._autocomplete.active_command()
            if selected:
                line = selected

        # Hide autocomplete on submit.
        if self._autocomplete is not None:
            self._autocomplete.display = False

        if self.agent is None or self._input_bar is None or self._conv_log is None:
            return
        # If we're already running a turn, ignore further submissions.
        if self._busy:
            self._conv_log.append_info("[dim]● busy — wait for the current turn to finish (or Ctrl+C).[/]")
            return

        self._input_bar.remember(line)

        if is_command(line):
            self._conv_log.append_info(f"[bold {BLUE}]❯[/] [dim]{line}[/]")
            self.run_worker(
                lambda l=line: self._run_command(l),
                thread=True,
                exclusive=True,
                name="command",
            )
            return

        # The agent appends this message at index = current len(messages).
        idx = len(self.agent.session.messages)
        self._conv_log.append_user(line, message_index=idx)
        self.run_worker(
            lambda l=line: self._run_turn(l),
            thread=True,
            exclusive=True,
            name="turn",
        )

    # ---------- worker tasks ----------

    def _run_turn(self, line: str) -> None:
        assert self.agent is not None
        try:
            self.agent.turn(line)
        except Exception as e:
            if self.renderer is not None:
                self.renderer.error(f"agent error: {type(e).__name__}: {e}")
        finally:
            self.call_from_thread(self.refresh_context_usage)
            self.call_from_thread(self.refresh_usage_quota)

    def _run_command(self, line: str) -> None:
        assert self.agent is not None
        was_new = line.split(maxsplit=1)[0] in ("/new", "/clear")
        was_load = line.split(maxsplit=1)[0] in ("/load", "/sessions")
        was_improve = line.split(maxsplit=1)[0] in ("/improve", "/enhance")
        try:
            result = dispatch(self.agent, line)
        except Exception as e:
            if self.renderer is not None:
                self.renderer.error(f"command error: {type(e).__name__}: {e}")
            return
        if result == "EXIT":
            self.call_from_thread(self._save_and_exit)
            return
        if was_new:
            # /new or /clear: clear the conv log and re-render the welcome banner.
            self.call_from_thread(self._rebanner_and_refresh)
        elif was_load:
            # /load: rebuild log to show loaded session's history.
            if self.renderer is not None and result:
                self.renderer.info(result)
            self.call_from_thread(self.rebuild_log)
            self.call_from_thread(self._sync_footer)
        elif was_improve:
            # Show the result and inject the improved text into the input bar.
            if result:
                if self.renderer is not None:
                    self.renderer.info(result)
                improved = _pending_improved_text[0]
                _pending_improved_text[0] = ""
                if improved and self._input_bar is not None:
                    self.call_from_thread(self._set_input, improved)
            self.call_from_thread(self._sync_footer)
        else:
            if result:
                if self.renderer is not None:
                    self.renderer.info(result)
            # Some commands change mode / model; resync footer.
            self.call_from_thread(self._sync_footer)

    def _sync_footer(self) -> None:
        if self.agent is None or self._footer is None:
            return
        self._footer.plan_mode = self.agent.ctx.plan_mode
        self._footer.yolo = self.agent.ctx.yolo
        self._footer.model = self.cfg.model
        running = sum(1 for s in self.mcp.servers.values() if s.running)
        failed = sum(1 for s in self.mcp.servers.values() if not s.running)
        self._footer.mcp_running = running
        self._footer.mcp_failed = failed
        self.refresh_context_usage()
        self.refresh_usage_quota()

    def _set_input(self, text: str) -> None:
        """Set the input bar text and refocus it (called from worker thread)."""
        if self._input_bar is not None:
            self._input_bar.value = text
            self._input_bar.cursor_position = len(text)
            self._input_bar.focus()

    def _rebanner_and_refresh(self) -> None:
        """Clear the conversation log and show fresh banner (after /new or /clear)."""
        if self._conv_log is None:
            return
        for child in list(self._conv_log.children):
            child.remove()
        self._conv_log._stop_waiting()
        self._conv_log.end_assistant()
        self._conv_log._tool_queue.clear()
        # Re-render the welcome banner.
        self._conv_log.append_info(_BANNER)
        self._conv_log.append_info(
            f"[dim]model: {self.cfg.model}  ·  cwd: {self.cwd}[/]"
        )
        if self.agent.ctx.yolo:
            self._conv_log.append_info("[red bold]● YOLO mode — risky commands run without confirmation.[/]")
        if self.agent.ctx.plan_mode:
            self._conv_log.append_info(f"[bold {PURPLE}]● PLAN mode — write/edit/bash disabled. Tab to toggle.[/]")
        self._conv_log.append_info("[dim]Type /help for commands. Tab toggles plan. F1 for keys.[/]")
        self._sync_footer()

    def _save_and_exit(self) -> None:
        if self.agent is not None and self.agent.session.messages:
            try:
                path = self.agent.session.save()
                if self._conv_log is not None:
                    self._conv_log.append_info(f"[dim]● session saved: {path}[/]")
            except Exception:
                pass
        self.exit()

    # ---------- actions ----------

    def action_toggle_plan(self) -> None:
        if self.agent is None:
            return
        self.agent.ctx.plan_mode = not self.agent.ctx.plan_mode
        self._sync_footer()
        if self._conv_log is not None:
            if self.agent.ctx.plan_mode:
                self._conv_log.append_info(f"[bold {PURPLE}]● PLAN mode on[/]")
            else:
                self._conv_log.append_info("[green]● PLAN mode off[/]")

    def action_clear_log(self) -> None:
        if self._conv_log is None:
            return
        # remove all mounted children
        for child in list(self._conv_log.children):
            child.remove()
        self._conv_log._stop_waiting()
        self._conv_log.end_assistant()
        self._conv_log._tool_queue.clear()

    # ---------- message-click actions (revert / fork) ----------

    def open_message_actions(self, message_index: int) -> None:
        """Called by UserMessageBlock.on_click. Shows the revert/fork modal."""
        if self.agent is None or self._busy:
            if self._conv_log is not None and self._busy:
                self._conv_log.append_info(
                    "[dim]● can't rewind while a turn is running.[/]"
                )
            return
        msgs = self.agent.session.messages
        if message_index < 0 or message_index >= len(msgs):
            return
        msg = msgs[message_index]
        if msg.get("role") != "user":
            return
        preview = msg.get("content") or ""
        if not isinstance(preview, str):
            preview = str(preview)
        can_revert = message_index in self.agent.session.snapshots and (
            self.agent.session_git is not None and self.agent.session_git.available
        )

        def handle(choice):
            if choice == "revert":
                self._do_revert(message_index)
            elif choice == "fork":
                self._do_fork(message_index)

        self.push_screen(MessageActionScreen(preview, can_revert), handle)

    def _do_revert(self, idx: int) -> None:
        assert self.agent is not None
        # Grab the message text BEFORE reverting drops it from the session,
        # so we can drop it back into the input bar for editing.
        msgs = self.agent.session.messages
        original = ""
        if 0 <= idx < len(msgs):
            c = msgs[idx].get("content")
            if isinstance(c, str):
                original = c
        ok, msg = self.agent.revert_to(idx)
        if self._conv_log is not None:
            tag = "yellow" if ok else "red"
            self._conv_log.append_info(f"[{tag}]● {msg}[/]")
        self.rebuild_log()
        self.refresh_context_usage()
        if ok and original and self._input_bar is not None:
            self._input_bar.value = original
            self._input_bar.cursor_position = len(original)
            self._input_bar.focus()

    def _do_fork(self, idx: int) -> None:
        assert self.agent is not None
        ok, msg = self.agent.fork(idx)
        if self._conv_log is not None:
            tag = "green" if ok else "red"
            self._conv_log.append_info(f"[{tag}]● {msg}[/]")
        self.rebuild_log()
        self.refresh_context_usage()

    @staticmethod
    def _preview_args_static(name: str, args: dict) -> str:
        if name in ("read", "write", "edit", "multi_edit", "ls"):
            return args.get("path", "")
        if name == "glob":
            return args.get("pattern", "")
        if name == "grep":
            return args.get("pattern", "")
        if name == "bash":
            return args.get("command", "")
        if name == "web_fetch":
            return args.get("url", "")
        if name == "todo_write":
            return f"{len(args.get('items', []))} items"
        try:
            return json.dumps(args)[:80]
        except Exception:
            return str(args)[:80]

    def rebuild_log(self) -> None:
        """Clear and re-render the conversation log from session.messages.

        Used after revert/fork — the session changed underneath the UI.
        Re-renders every message including tool calls and results.
        """
        if self._conv_log is None or self.agent is None:
            return
        for child in list(self._conv_log.children):
            child.remove()
        self._conv_log._stop_waiting()
        self._conv_log.end_assistant()
        self._conv_log._tool_queue.clear()
        msgs = self.agent.session.messages
        i = 0
        while i < len(msgs):
            m = msgs[i]
            role = m.get("role")
            content = m.get("content")
            tool_calls = m.get("tool_calls") or []

            if role == "user" and isinstance(content, str):
                self._conv_log.append_user(content, message_index=i, start_waiting=False)
                i += 1

            elif role == "assistant":
                if isinstance(content, str) and content:
                    self._conv_log.append_assistant_delta(content)
                    self._conv_log.end_assistant()
                # Render each tool call with its result paired sequentially.
                for tc in tool_calls:
                    fn = tc.get("function") or {}
                    name = fn.get("name", "")
                    raw_args = fn.get("arguments") or "{}"
                    try:
                        args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    except json.JSONDecodeError:
                        args = {"_raw": raw_args}
                    preview = CrofApp._preview_args_static(name, args)
                    self._conv_log.append_tool_call(name, preview, args)
                # Advance past the assistant message
                i += 1
                # Consume tool result messages (one per tool_call, in order)
                for _ in tool_calls:
                    if i < len(msgs) and msgs[i].get("role") == "tool":
                        result_content = msgs[i].get("content", "")
                        result_str = result_content if isinstance(result_content, str) else json.dumps(result_content)
                        self._conv_log.append_tool_result("", result_str)
                        i += 1

            elif role == "tool":
                # Orphan tool result (shouldn't happen but handle gracefully)
                result_str = content if isinstance(content, str) else json.dumps(content or "")
                self._conv_log.append_tool_result("", result_str)
                i += 1

            else:
                i += 1

    _interrupt_pending: bool = False

    def action_interrupt(self) -> None:
        if self._busy and self._interrupt_pending:
            # Second tap — execute the interrupt.
            self._interrupt_pending = False
            # Set the flag first so the worker thread sees it as soon as it
            # wakes up, then abort the HTTP connection.
            if self.renderer is not None:
                self.renderer.request_interrupt()
            from crof_code.api import cancel_stream

            cancel_stream()
            if self._input_bar is not None and self._input_bar.value:
                self._input_bar.value = ""
            if self._conv_log is not None:
                self._conv_log.append_info("[yellow]● interrupt requested[/]")
        elif self._busy:
            # First tap while busy — arm the pending flag.
            self._interrupt_pending = True
            self.set_timer(2.0, self._clear_interrupt_pending)
            if self._conv_log is not None:
                self._conv_log.append_info("[yellow]● press Esc again to interrupt[/]")
        else:
            # Not busy — first Esc dismisses autocomplete if visible, otherwise clear input.
            if self._autocomplete is not None and self._autocomplete.display:
                self._autocomplete.display = False
            elif self._input_bar is not None and self._input_bar.value:
                self._input_bar.value = ""

    def _clear_interrupt_pending(self) -> None:
        self._interrupt_pending = False

    def action_help(self) -> None:
        self.push_screen(HelpScreen())

    def action_enhance_prompt(self) -> None:
        """Improve / enhance the current input text (triggered by Ctrl+E / Ctrl+I)."""
        text = _pending_text_to_enhance[0]
        _pending_text_to_enhance[0] = ""
        if not text:
            return
        if self._busy:
            if self._conv_log is not None:
                self._conv_log.append_info("[dim]● busy — wait for the current turn to finish.[/]")
            return
        line = f"/improve {text}"
        if self._conv_log is not None:
            self._conv_log.append_info(f"[bold {BLUE}]❯[/] [dim]/improve[/]")
        self.run_worker(
            lambda l=line: self._run_command(l),
            thread=True,
            exclusive=True,
            name="command",
        )

    async def action_quit(self) -> None:
        # Save session and quit.
        self._save_and_exit()

    # ---------- shutdown ----------

    def on_unmount(self) -> None:
        # Best-effort: stop MCP servers when the UI tears down.
        try:
            self.mcp.stop_all()
        except Exception:
            pass
