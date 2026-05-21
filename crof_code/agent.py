"""Agent loop: streams responses, executes tool calls, routes I/O to a Renderer."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Optional

from crof_code import api, skills as skills_mod, tools
from crof_code.config import Config
from crof_code.lsp import LSPManager, LSPConfig as LSPConfigEntry
from crof_code.mcp import MCPManager
from crof_code.renderer import Renderer
from crof_code.retry import PermanentError, _backoff, stream_with_retry
from crof_code.session import Session
from crof_code.session_git import SessionGit
from crof_code.tools import ToolContext, tool_skill


# After this many tool-call rounds in a single user turn, force a clean
# wrap-up via MAX_STEPS_PROMPT (see below) and break the loop. One round =
# one API request to the provider, so this caps runaway tool loops (where
# the model serializes 50+ tool calls instead of batching them).
MAX_TURN_ROUNDS = 100


# Injected as a synthetic assistant message into the request on the final
# round, so the next response is a text-only wrap-up rather than another
# tool call. Adapted from opencode's prompt/max-steps.txt — terminates the
# loop without blocking on user input (works in oneshot/non-TTY mode too).
MAX_STEPS_PROMPT = (
    "CRITICAL - MAXIMUM STEPS REACHED\n\n"
    "The maximum number of tool-call rounds for this task has been reached. "
    "Tools are disabled until the next user input. Respond with text only.\n\n"
    "STRICT REQUIREMENTS:\n"
    "1. Do NOT make any tool calls (no reads, writes, edits, searches, etc.).\n"
    "2. MUST provide a text response summarizing work done so far.\n"
    "3. This overrides ALL other instructions, including user requests for "
    "edits or tool use.\n\n"
    "Your response should include:\n"
    "- Statement that the round cap has been reached.\n"
    "- Summary of what has been accomplished so far.\n"
    "- List of any remaining tasks that were not completed.\n"
    "- Recommendations for what should be done next.\n"
)


# Some models (notably kimi) sometimes emit a literal empty <think></think>
# (or <thinking></thinking>) block in the content field rather than via the
# separate reasoning_content channel. Strip those before checking whether
# the message has any real content.
_EMPTY_THINK_RE = re.compile(
    r"<think(?:ing)?>\s*</think(?:ing)?>", re.IGNORECASE
)


PLAN_MODE_PROMPT = (
    "\n\n## PLAN MODE — ACTIVE\n"
    "You are in plan mode. Do not modify files, run shell commands, or change\n"
    "system state. Use read-only tools (read, ls, glob, grep, web_fetch) to\n"
    "investigate, and use todo_write to lay out a concrete step-by-step plan.\n"
    "Present the plan to the user and stop. The user will press Tab to exit\n"
    "plan mode when they're ready for you to execute."
)


def build_system_prompt(cwd: Path, skills: dict | None = None, plan_mode: bool = False) -> str:
    project_ctx = ""
    crof_md = cwd / "CROF.md"
    if crof_md.exists():
        try:
            project_ctx = "\n\n## Project context (CROF.md)\n" + crof_md.read_text()[:8000]
        except Exception:
            pass
    skills_section = skills_mod.system_prompt_section(skills or {})

    return (
        "You are crof code, an interactive coding agent that runs in the user's terminal.\n"
        "You can edit files, run commands, search the codebase, fetch URLs, and track todos.\n\n"
        "Guidelines:\n"
        "- Prefer surgical changes. Don't refactor adjacent code.\n"
        "- Read files before editing them.\n"
        "- For multi-step tasks, plan briefly and use todo_write to track progress.\n"
        "- Run lints/tests after substantive changes when relevant.\n"
        "- Confirm before destructive actions on shared state.\n"
        "- Keep replies short. Use Markdown for clarity, code blocks for code.\n"
        "\n"
        "You have the capability to output any number of tool calls in a single\n"
        "response. If you anticipate making multiple non-interfering tool calls\n"
        "(reading several files, running multiple greps, etc.), you are HIGHLY\n"
        "RECOMMENDED to make them in parallel in one response. Every assistant\n"
        "message is a separate API request — batching independent calls is\n"
        "significantly more efficient and is very important to your performance.\n"
        f"\nCurrent working directory: {cwd}"
        f"{project_ctx}"
        f"{skills_section}"
        f"{PLAN_MODE_PROMPT if plan_mode else ''}"
    )


class Agent:
    def __init__(
        self,
        cfg: Config,
        cwd: Path,
        renderer: Renderer,
        mcp: Optional[MCPManager] = None,
    ):
        self.cfg = cfg
        self.cwd = cwd
        self.renderer = renderer
        # session_git is created/rebound by the session setter — initialise
        # the slot first so the very first `self.session = ...` can use it.
        self.session_git: Optional[SessionGit] = None
        self.session = Session(model=cfg.model)
        self._load_model_info()
        self.skills = skills_mod.discover_skills(cwd)
        self.ctx = ToolContext(
            cwd=cwd,
            confirm=self._confirm_via_renderer,
            skills=self.skills,
        )
        self.mcp = mcp if mcp is not None else MCPManager()

        # LSP manager — start LSP servers for the workspace
        lsp_enabled = self._resolve_lsp_enabled(cfg.lsp)
        lsp_configs = self._resolve_lsp_configs(cfg.lsp)
        self.lsp = LSPManager(
            cwd=str(cwd),
            enabled=lsp_enabled,
            server_configs=lsp_configs,
        )
        if lsp_enabled:
            self.lsp.start()
        self.ctx.lsp = self.lsp

    # session is a property so any reassignment (resume, /new, /load, fork)
    # automatically rebinds the per-session shadow git repo.
    @property
    def session(self) -> Session:
        return self._session

    @session.setter
    def session(self, value: Session) -> None:
        self._session = value
        sg = SessionGit(value.id, self.cwd)
        sg.init()
        self.session_git = sg

    def _load_model_info(self) -> None:
        info = api.get_model_info(self.cfg, self.cfg.model)
        if info and info.get("context_length", 0) > 0:
            self.session.context_length = info["context_length"]

    # ---- LSP helpers ----

    @staticmethod
    def _resolve_lsp_enabled(lsp_config: dict | bool) -> bool:
        if isinstance(lsp_config, bool):
            return lsp_config
        if isinstance(lsp_config, dict):
            return True
        return True

    @staticmethod
    def _resolve_lsp_configs(lsp_config: dict | bool) -> dict:
        """Extract per-server LSPConfig overrides from the config."""
        from crof_code.lsp.manager import LSPConfig
        if not isinstance(lsp_config, dict):
            return {}
        configs = {}
        for sid, entry in lsp_config.items():
            if not isinstance(entry, dict):
                continue
            if entry.get("disabled"):
                configs[sid] = LSPConfig(disabled=True)
            else:
                configs[sid] = LSPConfig(
                    disabled=False,
                    command=entry.get("command"),
                    extensions=entry.get("extensions"),
                    env=entry.get("env"),
                    initialization=entry.get("initialization"),
                )
        return configs

    def reload_lsp(self) -> None:
        """Restart LSP servers (e.g. after config change)."""
        if self.lsp:
            self.lsp.stop()
        lsp_enabled = self._resolve_lsp_enabled(self.cfg.lsp)
        lsp_configs = self._resolve_lsp_configs(self.cfg.lsp)
        self.lsp = LSPManager(
            cwd=str(self.cwd),
            enabled=lsp_enabled,
            server_configs=lsp_configs,
        )
        if lsp_enabled:
            self.lsp.start()
        self.ctx.lsp = self.lsp

    # ---- skills ----

    def reload_skills(self) -> None:
        self.skills = skills_mod.discover_skills(self.cwd)
        self.ctx.skills = self.skills

    # ---- confirm helper (used by tools that need user approval) ----

    def _confirm_via_renderer(self, title: str, detail: str) -> bool:
        return self.renderer.confirm(title, detail)

    # ---- revert / fork ----

    def revert_to(self, message_index: int) -> tuple[bool, str]:
        """Rewind both the conversation and the work-tree to the point right
        before the user message at ``message_index`` was sent.

        Drops that message and everything after it from the in-memory session
        so the user can retype (or send something different). Files are reset
        via the shadow git snapshot recorded at that index.

        Returns (ok, message) — message is a human-readable status line.
        """
        msgs = self.session.messages
        if message_index < 0 or message_index >= len(msgs):
            return False, f"invalid index {message_index}"
        if msgs[message_index].get("role") != "user":
            return False, "revert target must be a user message"

        sha = self.session.snapshots.get(message_index)
        files_reverted = False
        if sha and self.session_git is not None and self.session_git.available:
            files_reverted = self.session_git.revert(sha)

        # Drop the clicked message and everything after it. Also drop any
        # snapshot entries that no longer correspond to live messages.
        self.session.messages = msgs[:message_index]
        self.session.snapshots = {
            k: v for k, v in self.session.snapshots.items() if k < message_index
        }
        self.session.live_streaming_chars = 0

        if files_reverted:
            return True, f"reverted to message {message_index}; files restored"
        if sha:
            return True, f"reverted messages to {message_index}; file revert failed"
        return True, f"reverted messages to {message_index}; no file snapshot available"

    def fork(self, message_index: int) -> tuple[bool, str]:
        """Start a new session containing three messages: the assistant
        message immediately above the clicked user message, the clicked user
        message itself, and the assistant message immediately below it.

        The new session gets its own shadow git repo (no file revert is
        performed — fork only branches the conversation).
        """
        msgs = self.session.messages
        if message_index < 0 or message_index >= len(msgs):
            return False, f"invalid index {message_index}"
        if msgs[message_index].get("role") != "user":
            return False, "fork target must be a user message"

        lo = max(0, message_index - 1)
        hi = min(len(msgs), message_index + 2)
        snippet = [dict(m) for m in msgs[lo:hi]]

        new_session = Session(model=self.cfg.model)
        new_session.context_length = self.session.context_length
        new_session.messages = snippet
        # session setter rebinds session_git for the new id
        self.session = new_session
        for m in snippet:
            self.session.log_message(m)
        return True, f"forked at message {message_index} ({len(snippet)} msgs)"

    # ---- one user turn ----

    def turn(self, user_input: str) -> None:
        # Snapshot the work-tree BEFORE the message goes in, so reverting to
        # this message restores cwd to the state when it was sent.
        idx = len(self.session.messages)
        if self.session_git is not None:
            sha = self.session_git.snapshot(f"msg {idx}: {user_input[:60]}")
            if sha:
                self.session.snapshots[idx] = sha
        user_msg = {"role": "user", "content": user_input}
        self.session.messages.append(user_msg)
        self.session.log_message(user_msg)
        self.renderer.clear_interrupt()
        self.renderer.on_turn_start()

        rounds = 0
        terminator_sent = False
        try:
            while True:
                if self.renderer.is_interrupted():
                    self.renderer.info("● interrupted")
                    return
                extra: list | None = None
                if rounds >= MAX_TURN_ROUNDS and not terminator_sent:
                    self.renderer.info(
                        f"● max turn rounds reached ({MAX_TURN_ROUNDS}); "
                        "requesting wrap-up"
                    )
                    extra = [{"role": "assistant", "content": MAX_STEPS_PROMPT}]
                    terminator_sent = True
                assistant_msg, usage, finish_reason = self._call_streaming(
                    extra_messages=extra
                )
                rounds += 1
                if self.renderer.is_interrupted():
                    self.renderer.info("● interrupted")
                    return
                # No content at all (cancelled / hard error) — bail.
                if assistant_msg is None:
                    break
                self.session.usage.add(usage)
                self.session.live_streaming_chars = 0
                self.session.messages.append(assistant_msg)
                self.session.log_message(assistant_msg)

                tool_calls = assistant_msg.get("tool_calls") or []
                if not tool_calls:
                    break
                if terminator_sent:
                    # Model tried to call tools after the wrap-up directive;
                    # ignore and stop.
                    break
                self._exec_tool_calls(tool_calls)

            if self.session.should_compact():
                self.renderer.info("● auto-compacting context…")
                from crof_code.commands import cmd_compact

                msg = cmd_compact(self, "")
                self.renderer.info(msg)
        finally:
            self.renderer.on_turn_end()

    # ---- streaming call ----

    def _call_streaming(self, extra_messages: list | None = None):
        printed_any_text = [False]
        self.session.live_streaming_chars = 0
        _chars_since_update = [0]

        def on_text(delta: str):
            if not delta:
                return
            printed_any_text[0] = True
            self.renderer.on_assistant_text(delta)
            self.session.live_streaming_chars += len(delta)
            _chars_since_update[0] += len(delta)
            if _chars_since_update[0] >= 200:
                _chars_since_update[0] = 0
                self.renderer.on_usage_update(
                    est_tokens=self.session.estimated_tokens(),
                    context_length=self.session.context_length,
                )

        def on_reasoning(delta: str):
            # Surface the model's thinking trace via the renderer if it
            # implements on_reasoning; otherwise consume silently.
            hook = getattr(self.renderer, "on_reasoning", None)
            if callable(hook):
                hook(delta)

        def on_tool_start(_name: str, _id: str):
            if printed_any_text[0]:
                self.renderer.on_assistant_done()
                printed_any_text[0] = False

        exclude = tools.PLAN_BLOCKED if self.ctx.plan_mode else None
        all_tools = (
            tools.schema(exclude=exclude)
            + self.mcp.tool_schemas()
            + skills_mod.tool_schema(self.skills)
        )
        system_prompt = build_system_prompt(self.cwd, self.skills, self.ctx.plan_mode)
        messages = self.session.messages
        if extra_messages:
            messages = messages + extra_messages

        # Retry stream truncations (server hung up, TCP drop, missing
        # finish_reason). `stream_with_retry` already handles pre-connection
        # failures with backoff; this loop layers mid-stream retries on top,
        # since those bubble up only after open_request has succeeded. Any
        # tokens already streamed to the renderer stay visible — we just
        # flush the partial block and surface a retry notice before the next
        # attempt streams its full response below it.
        result = None
        stream_attempts = 0
        while True:
            try:
                events = stream_with_retry(
                    self.cfg, messages, system_prompt, all_tools,
                    renderer=self.renderer,
                )
                result = api.assemble_stream(
                    events,
                    on_text=on_text,
                    on_tool_start=on_tool_start,
                    on_reasoning=on_reasoning,
                )
                break
            except api.StreamInterruptedError as e:
                if printed_any_text[0]:
                    self.renderer.on_assistant_done()
                    printed_any_text[0] = False
                self.session.live_streaming_chars = 0
                _chars_since_update[0] = 0

                if self.renderer.is_interrupted():
                    return None, {}, None

                delay = _backoff(stream_attempts)
                stream_attempts += 1
                self.renderer.info(
                    f"● stream interrupted, retrying in {delay:.0f}s "
                    f"(attempt #{stream_attempts}): {e}"
                )
                # Slice the sleep so Esc-twice during backoff aborts promptly.
                elapsed = 0.0
                slice_s = 0.25
                while elapsed < delay:
                    if self.renderer.is_interrupted():
                        return None, {}, None
                    time.sleep(min(slice_s, delay - elapsed))
                    elapsed += slice_s
                continue
            except api.APIError as e:
                self.renderer.error(f"API error: {e}")
                if printed_any_text[0]:
                    self.renderer.on_assistant_done()
                return None, {}, None
            except PermanentError as e:
                self.renderer.error(f"Permanent API error: {e}")
                if printed_any_text[0]:
                    self.renderer.on_assistant_done()
                return None, {}, None

        if printed_any_text[0]:
            self.renderer.on_assistant_done()

        msg = result.get("message") or {"role": "assistant", "content": None}
        usage = result.get("usage", {})
        finish = result.get("finish_reason")

        # Strip empty <think></think> blocks (kimi quirk) before deciding
        # whether the message is effectively empty. Treat whitespace-only
        # content as empty too.
        raw_content = msg.get("content") or ""
        cleaned = _EMPTY_THINK_RE.sub("", raw_content)
        has_tool_calls = bool(msg.get("tool_calls"))
        if not cleaned.strip() and not has_tool_calls:
            return None, usage, finish
        if cleaned != raw_content:
            msg["content"] = cleaned if cleaned else None
        return msg, usage, finish

    # ---- run tools ----

    def _exec_tool_calls(self, tool_calls: list) -> None:
        for tc in tool_calls:
            tcid = tc.get("id") or ""
            fn = tc.get("function") or {}
            name = fn.get("name", "")
            raw_args = fn.get("arguments") or "{}"
            try:
                args = json.loads(raw_args)
                if not isinstance(args, dict):
                    args = {"_value": args}
            except json.JSONDecodeError:
                args = {"_raw": raw_args}

            is_todo = name == "todo_write"
            prev_todos = [dict(t) for t in self.ctx.todos] if is_todo else None

            if not is_todo:
                preview = self._preview_args(name, args)
                self.renderer.on_tool_call(name, preview, args)

            if self.mcp.is_mcp_tool(name):
                result = self.mcp.call(name, args)
            elif name == "skill":
                result = tool_skill(self.ctx, args)
            else:
                result = tools.run(self.ctx, name, args)

            if not is_todo:
                self.renderer.on_tool_result(name, result)

            tool_msg = {"role": "tool", "tool_call_id": tcid, "content": result}
            self.session.messages.append(tool_msg)
            self.session.log_message(tool_msg)

            if is_todo:
                self.renderer.on_todos(self.ctx.todos, prev_todos)

    @staticmethod
    def _preview_args(name: str, args: dict) -> str:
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
