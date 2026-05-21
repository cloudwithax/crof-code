"""Tools: filesystem, search, shell, todos, web fetch.

Each tool has:
  - name, description, input_schema (JSON Schema)
  - a Python implementation (ctx, args) -> str

A ToolContext carries shared agent state (cwd, todos, confirm fn).
"""

from __future__ import annotations

import difflib
import fnmatch
import glob as globlib
import html.parser
import os
import re
import subprocess
import urllib.error
import urllib.request
from crof_code.lsp import LSPManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

# ---------- context ----------

ConfirmFn = Callable[[str, str], bool]  # (title, detail) -> approved


@dataclass
class ToolContext:
    cwd: Path
    confirm: ConfirmFn
    todos: list = field(default_factory=list)
    # safety: refuse paths that escape cwd unless absolute is allowed
    allow_outside_cwd: bool = True
    # YOLO mode: skip risky-command confirmation prompts
    yolo: bool = False
    # Plan mode: research-only. Tools listed in PLAN_BLOCKED return refusal.
    plan_mode: bool = False
    # skill registry (populated by agent at startup)
    skills: dict = field(default_factory=dict)
    # LSP manager (populated by agent at startup)
    lsp: "LSPManager | None" = None


# Tools the model cannot invoke while plan mode is active.
PLAN_BLOCKED: frozenset[str] = frozenset({"write", "edit", "multi_edit", "bash"})


# ---------- helpers ----------

def _resolve(ctx: ToolContext, path: str) -> Path:
    p = Path(path)
    if not p.is_absolute():
        p = ctx.cwd / p
    return p


def _lsp_diagnostics(ctx: ToolContext, path: Path) -> str:
    """Run LSP diagnostics on a file after a write/edit and return formatted results."""
    if ctx.lsp is None or not ctx.lsp.enabled:
        return ""
    try:
        results = ctx.lsp.touch_file(str(path), wait_for_diagnostics=True)
        if not results:
            return ""
        lines = ["", "\033[2m  ── LSP diagnostics ──\033[0m"]
        total = 0
        for sid, diags in results.items():
            errors = [d for d in diags if d.severity == 1]
            warnings = [d for d in diags if d.severity == 2]
            if not errors and not warnings:
                continue
            total += len(errors) + len(warnings)
            if errors:
                lines.append(f"  \033[31m{sid} ({len(errors)} error(s))\033[0m")
                for d in errors:
                    lines.append(f"    {d.pretty()}")
            if warnings:
                lines.append(f"  \033[33m{sid} ({len(warnings)} warning(s))\033[0m")
                for d in warnings:
                    lines.append(f"    {d.pretty()}")
        if total == 0:
            return ""
        return "\n".join(lines)
    except Exception:
        return ""


def _truncate(s: str, n: int) -> str:
    if len(s) <= n:
        return s
    return s[:n] + f"\n... [truncated {len(s) - n} chars]"


# ---------- diff helpers ----------

_DIFF_CONTEXT = 2  # lines of surrounding context


def _generate_diff(text_before: str, text_after: str, path: str, filepath: Path) -> str:
    """Generate a colorized unified diff between two text blocks.

    Returns an ANSI-colored string suitable for terminal display, or empty
    if nothing changed.
    """
    if text_before == text_after:
        return ""
    before_lines = text_before.splitlines(keepends=True)
    after_lines = text_after.splitlines(keepends=True)
    diff_lines = list(
        difflib.unified_diff(
            before_lines,
            after_lines,
            fromfile=str(filepath),
            tofile=str(filepath),
            n=_DIFF_CONTEXT,
        )
    )
    if not diff_lines:
        return ""
    # Colorize and format
    out: list[str] = []
    # ── diff ── header
    out.append(f"\033[2m  ── diff ──\033[0m")
    for line in diff_lines:
        # Skip the unified-diff header lines (---/+++)
        if line.startswith("---") or line.startswith("+++"):
            continue
        if line.startswith("@"):
            # Hunk header — dim
            out.append(f"\033[2m{line.rstrip()}\033[0m")
        elif line.startswith("+"):
            out.append(f"\033[32m{line.rstrip()}\033[0m")
        elif line.startswith("-"):
            out.append(f"\033[31m{line.rstrip()}\033[0m")
        else:
            out.append(f"\033[2m{line.rstrip()}\033[0m")
    return "\n".join(out)


def _truncate_diff(diff: str, max_lines: int = 40) -> str:
    """Truncate a diff to at most max_lines, preserving the diff header."""
    lines = diff.splitlines()
    if len(lines) <= max_lines:
        return diff
    # Keep first (max_lines - 2) lines, then show a truncation warning
    kept = lines[: max_lines - 2]
    kept.append(f"\033[2m  … ({len(lines) - max_lines + 2} more diff lines truncated)\033[0m")
    return "\n".join(kept)


# ---------- fs ----------

def tool_read(ctx: ToolContext, args: dict) -> str:
    path = _resolve(ctx, args["path"])
    if not path.exists():
        return f"error: file not found: {path}"
    if path.is_dir():
        return f"error: is a directory: {path} (use ls)"
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except Exception as e:
        return f"error: {e}"
    offset = int(args.get("offset", 0))
    limit = int(args.get("limit", 2000))
    selected = lines[offset:offset + limit]
    out = "".join(f"{offset + i + 1:5}| {line}" for i, line in enumerate(selected))
    total = len(lines)
    if offset + limit < total:
        out += f"\n... ({total - offset - limit} more lines, total {total})"
    return out or "(empty file)"


def tool_write(ctx: ToolContext, args: dict) -> str:
    path = _resolve(ctx, args["path"])
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(args["content"])
    lsp = _lsp_diagnostics(ctx, path)
    msg = f"wrote {path} ({len(args['content'])} bytes)"
    if lsp:
        msg += lsp
    return msg


def tool_edit(ctx: ToolContext, args: dict) -> str:
    path = _resolve(ctx, args["path"])
    if not path.exists():
        return f"error: file not found: {path}"
    text = path.read_text(encoding="utf-8", errors="replace")
    old, new = args["old"], args["new"]
    if old == new:
        return "error: old and new are identical"
    if old not in text:
        return "error: 'old' not found in file"
    replace_all = bool(args.get("replace_all", False))
    count = text.count(old)
    if not replace_all and count > 1:
        return f"error: 'old' appears {count} times; pass replace_all=true or include more context"
    out = text.replace(old, new) if replace_all else text.replace(old, new, 1)
    path.write_text(out, encoding="utf-8")
    diff = _truncate_diff(_generate_diff(text, out, str(path), path))
    diff_section = f"\n{diff}" if diff else ""
    result = f"edited {path} ({count if replace_all else 1} replacement{'s' if (count if replace_all else 1) != 1 else ''}){diff_section}"
    lsp = _lsp_diagnostics(ctx, path)
    if lsp:
        result += lsp
    return result


def tool_multi_edit(ctx: ToolContext, args: dict) -> str:
    path = _resolve(ctx, args["path"])
    if not path.exists():
        return f"error: file not found: {path}"
    text = path.read_text(encoding="utf-8", errors="replace")
    original = text  # save for diff
    edits = args.get("edits", [])
    applied = 0
    for i, e in enumerate(edits):
        old, new = e.get("old", ""), e.get("new", "")
        replace_all = bool(e.get("replace_all", False))
        if old not in text:
            return f"error: edit #{i + 1}: 'old' not found"
        count = text.count(old)
        if not replace_all and count > 1:
            return f"error: edit #{i + 1}: 'old' appears {count} times; need replace_all or more context"
        text = text.replace(old, new) if replace_all else text.replace(old, new, 1)
        applied += 1
    path.write_text(text, encoding="utf-8")
    diff = _truncate_diff(_generate_diff(original, text, str(path), path)) if applied else ""
    diff_section = f"\n{diff}" if diff else ""
    result = f"applied {applied} edit(s) to {path}{diff_section}"
    lsp = _lsp_diagnostics(ctx, path)
    if lsp:
        result += lsp
    return result


def tool_ls(ctx: ToolContext, args: dict) -> str:
    path = _resolve(ctx, args.get("path", "."))
    if not path.exists():
        return f"error: not found: {path}"
    if not path.is_dir():
        return f"error: not a directory: {path}"
    entries = sorted(path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    out_lines = []
    for entry in entries:
        if entry.name.startswith(".") and not args.get("hidden"):
            continue
        marker = "/" if entry.is_dir() else ""
        try:
            size = entry.stat().st_size if entry.is_file() else ""
        except OSError:
            size = ""
        out_lines.append(f"{entry.name}{marker}\t{size}")
    return "\n".join(out_lines) or "(empty)"


# ---------- search ----------

_DEFAULT_IGNORES = {
    ".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache",
    ".pytest_cache", "dist", "build", ".next", ".cache", ".idea", ".vscode",
}


def _iter_files(root: Path, max_files: int = 5000):
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _DEFAULT_IGNORES]
        for name in filenames:
            yield Path(dirpath) / name
            count += 1
            if count >= max_files:
                return


def tool_glob(ctx: ToolContext, args: dict) -> str:
    root = _resolve(ctx, args.get("path", "."))
    pattern = args["pattern"]
    matches: list[Path] = []
    if any(ch in pattern for ch in ("/", "**")):
        full_pattern = str(root / pattern) if not Path(pattern).is_absolute() else pattern
        for m in globlib.glob(full_pattern, recursive=True):
            matches.append(Path(m))
    else:
        for f in _iter_files(root):
            if fnmatch.fnmatch(f.name, pattern):
                matches.append(f)
    matches = sorted(
        matches,
        key=lambda p: p.stat().st_mtime if p.exists() else 0,
        reverse=True,
    )[:200]
    return "\n".join(str(m) for m in matches) or "(no matches)"


def tool_grep(ctx: ToolContext, args: dict) -> str:
    root = _resolve(ctx, args.get("path", "."))
    try:
        pattern = re.compile(args["pattern"])
    except re.error as e:
        return f"error: bad regex: {e}"
    file_pattern = args.get("glob")
    max_results = int(args.get("max_results", 100))
    hits: list[str] = []
    for fp in _iter_files(root):
        if file_pattern and not fnmatch.fnmatch(fp.name, file_pattern):
            continue
        try:
            with open(fp, "r", encoding="utf-8", errors="replace") as f:
                for line_num, line in enumerate(f, 1):
                    if pattern.search(line):
                        hits.append(f"{fp}:{line_num}:{line.rstrip()}")
                        if len(hits) >= max_results:
                            return "\n".join(hits) + f"\n... [{max_results} hit limit]"
        except (OSError, UnicodeDecodeError):
            continue
    return "\n".join(hits) or "(no matches)"


# ---------- bash ----------

_RISKY_PATTERNS = [
    r"\brm\s+-[rf]+\b",
    r"\bsudo\b",
    r"\bdd\s+if=",
    r"\bmkfs\b",
    r":\(\)\{",  # fork bomb
    r"\bchmod\s+-R\s+0?77",
    r">\s*/dev/sd",
    r"\bshutdown\b|\breboot\b|\bhalt\b",
    r"\bgit\s+push\s+.*--force\b|\bgit\s+push\s+.*-f\b",
    r"\bgit\s+reset\s+--hard\b",
]


def _is_risky(cmd: str) -> bool:
    return any(re.search(p, cmd) for p in _RISKY_PATTERNS)


def tool_bash(ctx: ToolContext, args: dict) -> str:
    cmd = args["command"]
    timeout = int(args.get("timeout", 60))
    if _is_risky(cmd) and not ctx.yolo:
        approved = ctx.confirm("bash (risky command)", cmd)
        if not approved:
            return "error: command rejected by user"
    try:
        proc = subprocess.run(
            cmd, shell=True, cwd=str(ctx.cwd),
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        return f"error: timed out after {timeout}s\n{(e.stdout or '') + (e.stderr or '')}"
    except Exception as e:
        return f"error: {e}"
    out = proc.stdout or ""
    err = proc.stderr or ""
    combined = out
    if err:
        combined += ("\n--- stderr ---\n" + err) if out else err
    combined = combined.rstrip() or "(no output)"
    if proc.returncode != 0:
        combined += f"\n[exit {proc.returncode}]"
    return _truncate(combined, 30000)


# ---------- todos ----------

def tool_todo_write(ctx: ToolContext, args: dict) -> str:
    items = args.get("items", [])
    if not isinstance(items, list):
        return "error: items must be a list"
    norm = []
    for it in items:
        if not isinstance(it, dict):
            continue
        norm.append({
            "content": str(it.get("content", "")),
            "status": str(it.get("status", "pending")),
        })
    ctx.todos = norm
    return f"ok: {len(norm)} todo(s) tracked"


# ---------- web fetch ----------

class _TextExtractor(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript") and self._skip > 0:
            self._skip -= 1
        if tag in ("p", "br", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"):
            self.parts.append("\n")

    def handle_data(self, data):
        if self._skip == 0:
            self.parts.append(data)


def tool_skill(ctx: ToolContext, args: dict) -> str:
    name = args.get("name", "").strip()
    skill = ctx.skills.get(name) if name else None
    if not skill:
        available = ", ".join(sorted(ctx.skills.keys())) or "(none)"
        return f"error: unknown skill '{name}'. available: {available}"
    from crof_code.skills import render_skill
    return render_skill(skill)


def tool_web_fetch(ctx: ToolContext, args: dict) -> str:
    url = args["url"]
    if not (url.startswith("http://") or url.startswith("https://")):
        return "error: url must start with http:// or https://"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "crof-code/0.1"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            ctype = resp.headers.get("Content-Type", "")
            raw = resp.read(2_000_000)  # cap at 2 MB
    except urllib.error.HTTPError as e:
        return f"error: HTTP {e.code}"
    except Exception as e:
        return f"error: {e}"
    body = raw.decode("utf-8", errors="replace")
    if "html" in ctype.lower():
        ex = _TextExtractor()
        try:
            ex.feed(body)
        except Exception:
            pass
        body = re.sub(r"\n{3,}", "\n\n", "".join(ex.parts)).strip()
    return _truncate(body, 50000)


def tool_lsp_diagnostics(ctx: ToolContext, args: dict) -> str:
    """Get LSP diagnostics for a file."""
    path = args.get("path", "")
    if not path:
        return "error: missing 'path'"
    if ctx.lsp is None or not ctx.lsp.enabled:
        return "LSP is not enabled (configure via config or /lsp)"
    resolved = _resolve(ctx, path)
    if not resolved.exists():
        return f"error: file not found: {resolved}"
    try:
        results = ctx.lsp.touch_file(str(resolved), wait_for_diagnostics=True)
    except Exception as e:
        return f"error: {e}"
    if not results:
        return "No LSP diagnostics for this file (no errors/warnings found)"
    lines = []
    for sid, diags in sorted(results.items()):
        if not diags:
            continue
        lines.append(f"\033[1m{sid}\033[0m ({len(diags)} diagnostic(s))")
        for d in diags:
            lines.append(f"  {d.pretty()}")
    return "\n".join(lines) if lines else "No diagnostics"


# ---------- registry ----------

TOOLS = {
    "read": {
        "fn": tool_read,
        "description": "Read a file with line numbers. Use offset/limit for large files.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path (relative to cwd or absolute)"},
                "offset": {"type": "integer", "description": "Line offset (0-indexed)"},
                "limit": {"type": "integer", "description": "Max lines to read (default 2000)"},
            },
            "required": ["path"],
        },
    },
    "write": {
        "fn": tool_write,
        "description": "Write content to a file (overwrites). Creates parent dirs.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
        },
    },
    "edit": {
        "fn": tool_edit,
        "description": "Replace 'old' with 'new' in a file. 'old' must be unique unless replace_all=true.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old": {"type": "string"},
                "new": {"type": "string"},
                "replace_all": {"type": "boolean"},
            },
            "required": ["path", "old", "new"],
        },
    },
    "multi_edit": {
        "fn": tool_multi_edit,
        "description": "Apply multiple sequential edits to a single file atomically.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "edits": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "old": {"type": "string"},
                            "new": {"type": "string"},
                            "replace_all": {"type": "boolean"},
                        },
                        "required": ["old", "new"],
                    },
                },
            },
            "required": ["path", "edits"],
        },
    },
    "ls": {
        "fn": tool_ls,
        "description": "List directory entries.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "hidden": {"type": "boolean", "description": "Include dotfiles"},
            },
        },
    },
    "glob": {
        "fn": tool_glob,
        "description": "Find files matching a glob pattern (e.g. '**/*.py'), newest first.",
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string"},
                "path": {"type": "string", "description": "Root dir (default cwd)"},
            },
            "required": ["pattern"],
        },
    },
    "grep": {
        "fn": tool_grep,
        "description": "Search files for a regex. Optionally restrict by filename glob.",
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Python regex"},
                "path": {"type": "string"},
                "glob": {"type": "string", "description": "Filename glob filter, e.g. *.py"},
                "max_results": {"type": "integer"},
            },
            "required": ["pattern"],
        },
    },
    "bash": {
        "fn": tool_bash,
        "description": "Run a shell command in cwd. Risky commands require user confirmation.",
        "input_schema": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "timeout": {"type": "integer", "description": "Seconds (default 60)"},
            },
            "required": ["command"],
        },
    },
    "todo_write": {
        "fn": tool_todo_write,
        "description": "Track a todo list. Pass the full updated list each time. Statuses: pending|in_progress|completed.",
        "input_schema": {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "content": {"type": "string"},
                            "status": {"type": "string", "enum": ["pending", "in_progress", "completed"]},
                        },
                        "required": ["content", "status"],
                    },
                }
            },
            "required": ["items"],
        },
    },
    "web_fetch": {
        "fn": tool_web_fetch,
        "description": "Fetch a URL and return its text (HTML stripped). Max 50k chars.",
        "input_schema": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
    },
    "lsp_diagnostics": {
        "fn": tool_lsp_diagnostics,
        "description": "Get LSP diagnostics (errors/warnings) for a file. Uses language servers to find real-time compile/type errors in your code. Useful to check if a file has issues after editing.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path to check for diagnostics"},
            },
            "required": ["path"],
        },
    },
}


def schema(exclude: set[str] | frozenset[str] | None = None) -> list[dict]:
    exclude = exclude or frozenset()
    return [
        {"name": name, "description": t["description"], "input_schema": t["input_schema"]}
        for name, t in TOOLS.items()
        if name not in exclude
    ]


def run(ctx: ToolContext, name: str, args: dict) -> str:
    if ctx.plan_mode and name in PLAN_BLOCKED:
        return (
            f"error: '{name}' is disabled in plan mode. "
            f"Finish planning, then ask the user to exit plan mode (Tab) to execute."
        )
    t = TOOLS.get(name)
    if not t:
        return f"error: unknown tool: {name}"
    try:
        return t["fn"](ctx, args)
    except KeyError as e:
        return f"error: missing required argument: {e}"
    except Exception as e:
        return f"error: {type(e).__name__}: {e}"
