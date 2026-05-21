"""Terminal UI: colors, markdown rendering, status helpers."""

from __future__ import annotations

import os
import re
import sys


# ---------- ANSI ----------

class C:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    ITALIC = "\033[3m"
    UNDER = "\033[4m"

    BLACK = "\033[30m"
    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    BLUE = "\033[34m"
    MAGENTA = "\033[35m"
    CYAN = "\033[36m"
    WHITE = "\033[37m"
    GREY = "\033[90m"

    BG_GREY = "\033[100m"


def term_width(default: int = 80) -> int:
    try:
        return min(os.get_terminal_size().columns, 100)
    except OSError:
        return default


def separator(char: str = "─") -> str:
    return f"{C.DIM}{char * term_width()}{C.RESET}"


def banner(model: str, cwd: str) -> str:
    title = f"{C.BOLD}{C.MAGENTA}crof{C.RESET} {C.BOLD}code{C.RESET}"
    sub = f"{C.DIM}{model}  ·  {cwd}{C.RESET}"
    return f"\n{title}\n{sub}\n"


# ---------- inline markdown ----------

_INLINE_PATTERNS = [
    (re.compile(r"\*\*(.+?)\*\*"), lambda m: f"{C.BOLD}{m.group(1)}{C.RESET}"),
    (re.compile(r"(?<![*_])\*([^*\n]+?)\*(?![*_])"), lambda m: f"{C.ITALIC}{m.group(1)}{C.RESET}"),
    (re.compile(r"(?<![_*])_([^_\n]+?)_(?![_*])"), lambda m: f"{C.ITALIC}{m.group(1)}{C.RESET}"),
    (re.compile(r"`([^`\n]+?)`"), lambda m: f"{C.CYAN}{m.group(1)}{C.RESET}"),
]


def render_inline(text: str) -> str:
    for pat, sub in _INLINE_PATTERNS:
        text = pat.sub(sub, text)
    return text


# ---------- block markdown ----------

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_FENCE_RE = re.compile(r"^```(\w*)\s*$")
_LIST_RE = re.compile(r"^(\s*)([-*+]|\d+\.)\s+(.*)$")


def render_markdown(text: str) -> str:
    out: list[str] = []
    in_code = False
    code_lang = ""
    code_buf: list[str] = []

    for raw in text.split("\n"):
        line = raw.rstrip()
        fence = _FENCE_RE.match(line.strip())
        if fence:
            if not in_code:
                in_code = True
                code_lang = fence.group(1)
                code_buf = []
            else:
                # close block
                lang_label = f" {code_lang}" if code_lang else ""
                out.append(f"{C.DIM}┌─{lang_label}{C.RESET}")
                for cl in code_buf:
                    out.append(f"{C.DIM}│{C.RESET} {C.GREEN}{cl}{C.RESET}")
                out.append(f"{C.DIM}└─{C.RESET}")
                in_code = False
                code_lang = ""
                code_buf = []
            continue

        if in_code:
            code_buf.append(line)
            continue

        h = _HEADING_RE.match(line)
        if h:
            level = len(h.group(1))
            content = render_inline(h.group(2))
            color = C.MAGENTA if level == 1 else C.CYAN if level == 2 else C.BLUE
            out.append(f"{C.BOLD}{color}{content}{C.RESET}")
            continue

        lm = _LIST_RE.match(line)
        if lm:
            indent, marker, rest = lm.group(1), lm.group(2), lm.group(3)
            bullet = "•" if marker in ("-", "*", "+") else marker
            out.append(f"{indent}{C.DIM}{bullet}{C.RESET} {render_inline(rest)}")
            continue

        out.append(render_inline(line))

    # close unclosed fence gracefully
    if in_code:
        for cl in code_buf:
            out.append(f"{C.DIM}│{C.RESET} {C.GREEN}{cl}{C.RESET}")

    return "\n".join(out)


# ---------- streaming print helpers ----------

def stream_text(text: str) -> None:
    """Print streamed text incrementally (no markdown processing per token)."""
    sys.stdout.write(text)
    sys.stdout.flush()


# Pretty labels for built-in tools. The raw tool id (the dict key in
# `tools.TOOLS`) is what the model emits and what dispatch uses; this map is
# applied only at render time. Anything not listed falls through to the
# generic title-casing in `display_name`.
_BUILTIN_DISPLAY_NAMES = {
    "read": "Read",
    "write": "Write",
    "edit": "Edit",
    "multi_edit": "MultiEdit",
    "ls": "List",
    "glob": "Glob",
    "grep": "Grep",
    "bash": "Bash",
    "todo_write": "TodoWrite",
    "web_fetch": "WebFetch",
    "lsp_diagnostics": "Diagnostics",
    "skill": "Skill",
}


def display_name(name: str) -> str:
    """Return a human-readable label for a tool id.

    - Built-in tools use the static map above.
    - MCP tools (``mcp__<server>__<tool>``) render as ``<server>: <Tool Title>``,
      stripping the noisy trailing ``_mcp`` some servers tack onto tool ids.
    - Anything else falls back to title-casing words split on ``_``.

    Pure display transform — the raw name is what the model sees, what
    dispatch uses, and what gets stored in session logs / compactor blocks.
    """
    if not name:
        return name
    if name in _BUILTIN_DISPLAY_NAMES:
        return _BUILTIN_DISPLAY_NAMES[name]
    if name.startswith("mcp__"):
        rest = name[len("mcp__"):]
        parts = rest.split("__", 1)
        if len(parts) == 2:
            server, tool = parts
        else:
            server, tool = "", parts[0]
        if tool.endswith("_mcp"):
            tool = tool[: -len("_mcp")]
        tool_pretty = " ".join(w.capitalize() for w in tool.split("_") if w) or tool
        if server:
            return f"{server}: {tool_pretty}"
        return tool_pretty
    pretty = " ".join(w.capitalize() for w in name.split("_") if w)
    return pretty or name


def tool_call_header(name: str, preview: str) -> str:
    preview = preview.replace("\n", " ")
    if len(preview) > 70:
        preview = preview[:70] + "…"
    return f"\n{C.GREEN}● {display_name(name)}{C.RESET}{C.DIM}({preview}){C.RESET}"


def tool_result_preview(result: str) -> str:
    lines = result.splitlines() or [""]
    head = lines[0][:78]
    if len(lines[0]) > 78:
        head += "…"
    extra = f"  (+{len(lines) - 1} lines)" if len(lines) > 1 else ""
    return f"  {C.DIM}↳ {head}{extra}{C.RESET}"


# ---------- todos: panel + in-place redraw + footer ----------

_TODO_ICONS = {"pending": "○", "in_progress": "◐", "completed": "●"}
_TODO_COLORS = {"pending": C.GREY, "in_progress": C.YELLOW, "completed": C.GREEN}

# Module-level state for in-place panel redraws.
# `active` is True iff the panel was the most recent thing printed via this module
# (i.e., nothing else has been written to stdout since). `lines` is the row count
# of the last-rendered panel (including any trailing newlines we emit).
_panel_state = {"active": False, "lines": 0}


def invalidate_panel() -> None:
    """Mark the panel as no longer the latest output. Next render prints fresh."""
    _panel_state["active"] = False
    _panel_state["lines"] = 0


def _short(s: str, limit: int = 40) -> str:
    s = s.replace("\n", " ").strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _todo_diffs(prev: list, curr: list) -> list[str]:
    """Return short transition tags showing what changed since `prev`."""
    prev_map = {t.get("content", ""): t.get("status", "pending") for t in prev}
    curr_map = {t.get("content", ""): t.get("status", "pending") for t in curr}
    diffs: list[str] = []
    for content, new in curr_map.items():
        old = prev_map.get(content)
        short = _short(content)
        if old is None:
            diffs.append(f"{C.CYAN}+ {short}{C.RESET}")
        elif old != new:
            if new == "completed":
                diffs.append(f"{C.GREEN}✓ {short}{C.RESET}")
            elif new == "in_progress":
                diffs.append(f"{C.YELLOW}▶ {short}{C.RESET}")
            elif new == "pending":
                diffs.append(f"{C.GREY}○ {short}{C.RESET}")
    for content in prev_map:
        if content not in curr_map:
            diffs.append(f"{C.RED}− {_short(content)}{C.RESET}")
    return diffs


def _progress_bar(done: int, total: int, width: int = 20) -> str:
    if total <= 0:
        return ""
    filled = width * done // total
    return f"{C.GREEN}{'█' * filled}{C.GREY}{'░' * (width - filled)}{C.RESET}"


def render_todos(todos: list, prev: list | None = None) -> str:
    """Render the full todo panel as a string.

    If `prev` is provided, prepend a one-line diff showing what changed.
    """
    if not todos:
        return ""
    done = sum(1 for t in todos if t.get("status") == "completed")
    total = len(todos)
    pct = int(100 * done / total) if total else 0
    bar = _progress_bar(done, total)

    lines: list[str] = []
    if prev is not None:
        diffs = _todo_diffs(prev, todos)
        if diffs:
            lines.append("  " + "   ".join(diffs))
    lines.append(
        f"{C.DIM}── todos ──{C.RESET}  {bar}  {C.BOLD}{done}/{total}{C.RESET} "
        f"{C.DIM}({pct}%){C.RESET}"
    )
    for t in todos:
        s = t.get("status", "pending")
        icon = _TODO_ICONS.get(s, "?")
        col = _TODO_COLORS.get(s, "")
        text = t.get("content", "")
        if s == "completed":
            text = f"{C.DIM}{text}{C.RESET}"
        elif s == "in_progress":
            text = f"{C.BOLD}{text}{C.RESET}"
        lines.append(f"  {col}{icon}{C.RESET} {text}")
    return "\n".join(lines)


def print_todo_panel(todos: list, prev: list | None = None) -> None:
    """Print the panel, redrawing in place if it's still the latest output."""
    rendered = render_todos(todos, prev)
    if not rendered:
        invalidate_panel()
        return
    line_count = rendered.count("\n") + 1
    if _panel_state["active"] and _panel_state["lines"] > 0:
        # Move cursor up to the start of the previous panel and clear to end of screen.
        sys.stdout.write(f"\033[{_panel_state['lines']}A\r\033[J")
        sys.stdout.flush()
    print(rendered)
    _panel_state["active"] = True
    _panel_state["lines"] = line_count


def render_todo_footer(todos: list) -> str:
    """One-line status to show above the REPL prompt when work is unfinished."""
    if not todos:
        return ""
    done = sum(1 for t in todos if t.get("status") == "completed")
    total = len(todos)
    if done == total:
        return ""
    in_prog = next((t for t in todos if t.get("status") == "in_progress"), None)
    if in_prog:
        marker = f"{C.YELLOW}▶{C.RESET} {_short(in_prog.get('content', ''), 60)}"
    else:
        pending = total - done
        marker = f"{C.GREY}…{C.RESET} {pending} pending"
    return f"{C.DIM}● todos: {C.RESET}{marker}  {C.DIM}[{done}/{total}]{C.RESET}"
