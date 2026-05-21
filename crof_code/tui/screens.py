"""Modal screens: confirm risky bash, model picker, onboarding, help."""

from __future__ import annotations

from typing import Optional

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, ListItem, ListView, Static

from crof_code.config import MODEL_MULTIPLIERS
from crof_code.tui.widgets import PURPLE


# ---------- confirm ----------

class ConfirmScreen(ModalScreen[bool]):
    """Yes/No dialog. Returns True (approved) or False."""

    BINDINGS = [
        Binding("escape", "deny", "Deny"),
        Binding("n", "deny", "Deny"),
        Binding("y", "approve", "Approve"),
    ]

    def __init__(self, title: str, detail: str):
        super().__init__()
        self._title = title
        self._detail = detail

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(Text(f"[!] confirm {self._title}", style="bold yellow"), id="title")
            yield Static(self._detail, id="detail")
            with Horizontal(id="buttons"):
                yield Button("No", id="no", variant="default")
                yield Button("Yes", id="yes", variant="warning")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")

    def action_approve(self) -> None:
        self.dismiss(True)

    def action_deny(self) -> None:
        self.dismiss(False)


# ---------- model picker ----------

class ModelPickerScreen(ModalScreen[Optional[str]]):
    """Pick a model from a list grouped by multiplier."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
    ]

    def __init__(self, models: list[dict], default_id: str):
        super().__init__()
        self._models = models
        self._default = default_id

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(Text("Pick a default model", style="bold"), id="title")

            groups: dict[float, list[dict]] = {}
            for m in self._models:
                mult = MODEL_MULTIPLIERS.get(m["id"], 1.0)
                groups.setdefault(mult, []).append(m)

            items: list[ListItem] = []
            for mult in sorted(groups.keys()):
                label = f"── {mult:g}x ──"
                items.append(ListItem(Label(Text(label, style="dim")), disabled=True))
                for m in sorted(groups[mult], key=lambda x: x["id"]):
                    mid = m["id"]
                    display = m.get("name") or mid
                    ctx = m.get("context_length")
                    from crof_code.onboarding import _fmt_context
                    ctx_str = f"  {_fmt_context(ctx)}" if isinstance(ctx, int) and ctx >= 1000 else ""
                    marker = "  ← current" if mid == self._default else ""
                    row = Text()
                    row.append(mid, style="bold")
                    row.append(ctx_str, style="dim")
                    row.append(f"  {display}", style="dim")
                    if marker:
                        row.append(marker, style="yellow")
                    item = ListItem(Label(row))
                    item.data = mid  # type: ignore[attr-defined]
                    items.append(item)

            yield ListView(*items, id="models")

            with Horizontal(id="buttons"):
                yield Button("Cancel", id="cancel")
                yield Button("Pick", id="pick", variant="primary")

    def on_mount(self) -> None:
        # Focus the list, jump to the current default if any.
        lv = self.query_one("#models", ListView)
        for i, item in enumerate(lv.children):
            if getattr(item, "data", None) == self._default:
                lv.index = i
                break

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        mid = getattr(event.item, "data", None)
        if mid:
            self.dismiss(mid)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "pick":
            lv = self.query_one("#models", ListView)
            sel = lv.highlighted_child
            mid = getattr(sel, "data", None) if sel is not None else None
            self.dismiss(mid)
        else:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


# ---------- onboarding ----------

class OnboardingScreen(ModalScreen[Optional[str]]):
    """First-run dialog asking for an API key. Returns the key or None."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
    ]

    def __init__(self, hint: Optional[str] = None):
        super().__init__()
        self._hint = hint or (
            "Get a key from https://crof.ai (looks like 'nahcrof_...'). "
            "It will be saved to ~/.crof/config.json with 0600 perms."
        )

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(Text("crof code — first-time setup", style=f"bold {PURPLE}"), id="title")
            yield Static(self._hint, id="hint")
            yield Input(placeholder="API key", password=True, id="key")
            with Horizontal(id="buttons"):
                yield Button("Cancel", id="cancel")
                yield Button("Save", id="save", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#key", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip() or None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "save":
            key = self.query_one("#key", Input).value.strip()
            self.dismiss(key or None)
        else:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


# ---------- help ----------

HELP_TEXT = """\
crof code — keys & commands

  Tab           Toggle plan mode (when input is empty)
  Ctrl+C        Interrupt the current turn / clear input
  Ctrl+D        Quit
  Ctrl+L        Clear the conversation log
  F1 / ?        Show this help
  Up / Down     Navigate input history

Slash commands (type in input):
  /help         Show all slash commands
  /model        Open model picker
  /yolo         Toggle YOLO mode
  /plan         Toggle plan mode
  /todos        Show current todos
  /cost         Session usage + crof.ai quota
  /history      Recent saved sessions
  /load <id>    Load a saved session
  /save         Save the current session
  /clear        Reset conversation
  /new          Fresh session
  /compact      Summarize old turns
  /sessions     List and pick a saved session
  /recall <q>   Search session log for past context
  /init         Create a CROF.md
  /mcp ...      MCP server management
  /skills       List skills
  /skill ...    Skill subcommands
  /quit         Exit
"""


class HelpScreen(ModalScreen[None]):
    BINDINGS = [
        Binding("escape", "close", "Close"),
        Binding("q", "close", "Close"),
        Binding("f1", "close", "Close"),
        Binding("question_mark", "close", "Close"),
    ]

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(HELP_TEXT)
            with Horizontal(id="buttons"):
                yield Button("Close", id="close", variant="primary")

    def on_button_pressed(self, _event: Button.Pressed) -> None:
        self.dismiss(None)

    def action_close(self) -> None:
        self.dismiss(None)


# ---------- message actions (revert/fork) ----------

class MessageActionScreen(ModalScreen[Optional[str]]):
    """Modal opened when the user clicks a previously-sent message.

    Returns one of: "revert", "fork", or None (cancel).
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("r", "pick_revert", "Revert"),
        Binding("f", "pick_fork", "Fork"),
    ]

    def __init__(self, preview: str, can_revert: bool):
        super().__init__()
        self._preview = preview
        self._can_revert = can_revert

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(Text("Rewind or fork from this message", style=f"bold {PURPLE}"), id="title")
            preview = self._preview.replace("\n", " ")
            if len(preview) > 200:
                preview = preview[:200] + "…"
            yield Static(Text(f"❯ {preview}", style="dim"), id="msg-preview")
            if not self._can_revert:
                yield Static(
                    Text("Revert unavailable: no file snapshot for this message "
                         "(session predates git tracking or git is missing).",
                         style="dim italic yellow"),
                    id="warn",
                )
            with Horizontal(id="buttons"):
                yield Button("Cancel", id="cancel")
                if self._can_revert:
                    yield Button("Revert", id="revert", variant="warning")
                yield Button("Fork", id="fork", variant="primary")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id
        if bid in ("revert", "fork"):
            self.dismiss(bid)
        else:
            self.dismiss(None)

    def action_pick_revert(self) -> None:
        if self._can_revert:
            self.dismiss("revert")

    def action_pick_fork(self) -> None:
        self.dismiss("fork")

    def action_cancel(self) -> None:
        self.dismiss(None)


# ---------- session picker ----------

class SessionPickerScreen(ModalScreen[Optional[str]]):
    """Pick a saved session to resume. Returns session id or None."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
    ]

    def __init__(self, summaries: list[dict], current_id: str):
        super().__init__()
        self._summaries = summaries
        self._current_id = current_id

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(Text("Resume a session", style="bold"), id="title")

            items: list[ListItem] = []
            for s in self._summaries:
                sid = s["id"]
                date = s.get("date", "?")
                model = s.get("model", "?")
                msgs = s["messages"]
                preview = s.get("preview", "")
                marker = "  ← active" if sid == self._current_id else ""

                row = Text()
                row.append(f"{date}  ", style="dim")
                row.append(model, style="bold")
                row.append(f"  ({msgs} msgs)", style="dim")
                if marker:
                    row.append(marker, style="yellow")
                item = ListItem(Label(row))
                item.data = sid  # type: ignore[attr-defined]
                items.append(item)

                # Preview line as a disabled sub-item
                if preview:
                    sub = Text()
                    sub.append(f"   {preview[:100]}", style="dim italic")
                    sub_item = ListItem(Label(sub), disabled=True)
                    sub_item.data = None  # type: ignore[attr-defined]
                    items.append(sub_item)

            yield ListView(*items, id="sessions")

            with Horizontal(id="buttons"):
                yield Button("Cancel", id="cancel")
                yield Button("Resume", id="resume", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#sessions", ListView).focus()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        sid = getattr(event.item, "data", None)
        if sid:
            self.dismiss(sid)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "resume":
            lv = self.query_one("#sessions", ListView)
            sel = lv.highlighted_child
            sid = getattr(sel, "data", None) if sel is not None else None
            self.dismiss(sid)
        else:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)
