"""Slash commands for the REPL.

Each command receives (agent, args_str) and returns:
  - "" or None -> nothing to print, continue
  - str        -> print and continue
  - "EXIT"     -> quit the REPL
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path

from crof_code import api, onboarding, skills as skills_mod
from crof_code.enhance import improve as _improve_prompt
from crof_code.onboarding import pick_model_interactive
from crof_code.config import REASONING_EFFORTS, model_multiplier
from crof_code.mcp import MCP_CONFIG_PATH
from crof_code.mcp.manager import remove_server_entry, write_server_entry
from crof_code.session import Session, cost_estimate
from crof_code.ui import C, display_name, render_markdown, render_todos

HELP = f"""{C.BOLD}Slash commands{C.RESET}
  {C.CYAN}/help{C.RESET}             Show this help
  {C.CYAN}/clear{C.RESET}            Reset the conversation (keeps session id)
  {C.CYAN}/new{C.RESET}              Start a fresh session
  {C.CYAN}/model{C.RESET} [name]     Interactive picker (no arg) or set model by name
  {C.CYAN}/reasoning{C.RESET} [lvl]   Show/set reasoning effort (none|low|medium|high)
  {C.CYAN}/cost{C.RESET}             Show local usage and live crof.ai quota
  {C.CYAN}/usage{C.RESET}            Show live crof.ai subscription balance
  {C.CYAN}/compact{C.RESET}          Summarize older turns to free context
  {C.CYAN}/sessions{C.RESET}         List and pick a saved session to resume
  {C.CYAN}/recall{C.RESET} <query>   Search session log for past context
  {C.CYAN}/history{C.RESET}          Show recent saved sessions
  {C.CYAN}/load{C.RESET} <id>        Load a saved session
  {C.CYAN}/save{C.RESET}             Save the current session to disk
  {C.CYAN}/init{C.RESET}             Create a starter CROF.md project context file
  {C.CYAN}/todos{C.RESET}            Print the current todo list
  {C.CYAN}/yolo{C.RESET} [on|off]    Toggle YOLO mode (skip risky-command confirmations)
  {C.CYAN}/plan{C.RESET} [on|off]    Toggle plan mode (Tab also toggles)
  {C.CYAN}/improve{C.RESET} <prompt>  Refine a prompt to be clearer and more specific
  {C.CYAN}/mcp{C.RESET} ...           MCP server management (see /mcp help)
  {C.CYAN}/prompt{C.RESET} <s/name>  Insert an MCP prompt into the conversation
  {C.CYAN}/skills{C.RESET}           List available skills
  {C.CYAN}/skill{C.RESET} ...         Invoke / inspect / scaffold skills (see /skill help)
  {C.CYAN}/login{C.RESET}            Change API key and default model
  {C.CYAN}/setup{C.RESET}            Re-run model picker (keep current API key)
  {C.CYAN}/lsp{C.RESET} [reload]     Show LSP server status or reload {C.DIM}(/lsp reload){C.RESET}
  {C.CYAN}/quit{C.RESET}, /q, /exit  Exit
"""

SKILL_HELP = f"""{C.BOLD}/skill subcommands{C.RESET}
  {C.CYAN}/skills{C.RESET}                                 List discovered skills (global + project)
  {C.CYAN}/skill show{C.RESET} <name>                      Print the skill's instructions
  {C.CYAN}/skill use{C.RESET} <name>                       Inject skill instructions into the conversation
  {C.CYAN}/skill new{C.RESET} <name> [--global|--project]  Scaffold a new skill ({C.DIM}default: global{C.RESET})
  {C.CYAN}/skill reload{C.RESET}                           Rediscover skills from disk
"""

# Module-level lists used by /improve / /enhance and Ctrl+E in the TUI.
# _pending_text_to_enhance — set by InputBar (Ctrl+E) before triggering
#                            the enhance action in the app.
# _pending_improved_text — set by cmd_improve so the UI caller can inject
#                          the rewritten prompt back into the input bar.
_pending_text_to_enhance: list[str] = [""]
_pending_improved_text: list[str] = [""]

MCP_HELP = f"""{C.BOLD}/mcp subcommands{C.RESET}
  {C.CYAN}/mcp list{C.RESET}                              List configured servers and their state
  {C.CYAN}/mcp tools{C.RESET} [server]                    List MCP tools (all servers or one)
  {C.CYAN}/mcp resources{C.RESET} [server]                List MCP resources
  {C.CYAN}/mcp prompts{C.RESET} [server]                  List MCP prompts
  {C.CYAN}/mcp reload{C.RESET}                            Restart all MCP servers from disk config
  {C.CYAN}/mcp remove{C.RESET} <name>                     Remove a server from config and stop it
  {C.CYAN}/mcp add{C.RESET} <name> [flags]                Install an MCP server
    stdio:  --command CMD [--arg A]... [--env K=V]...
    http :  --url URL [--header K:V]...
    common: --transport stdio|http  --timeout SECS  --disabled
"""


def cmd_help(agent, _args: str) -> str:
    return HELP


def cmd_clear(agent, _args: str) -> str:
    agent.session.messages = []
    agent.ctx.todos = []
    return f"{C.GREEN}● cleared conversation{C.RESET}"


def cmd_new(agent, _args: str) -> str:
    agent.session = Session(model=agent.cfg.model)
    agent.ctx.todos = []
    return f"{C.GREEN}● new session: {agent.session.id}{C.RESET}"


def cmd_model(agent, args: str) -> str:
    if not args.strip():
        new_model = pick_model_interactive(agent.cfg, renderer=agent.renderer)
        agent.cfg.model = new_model
        agent.session.model = new_model
        agent.cfg.save()
    else:
        agent.cfg.model = args.strip()
        agent.session.model = agent.cfg.model
    api.refresh_model_catalog()
    agent._load_model_info()
    ctx = agent.session.context_length
    return f"{C.GREEN}● model set to {agent.cfg.model}{C.RESET}  {C.DIM}({ctx:,} context window){C.RESET}"


def cmd_reasoning(agent, args: str) -> str:
    info = api.get_model_info(agent.cfg, agent.cfg.model) or {}
    supported = info.get("supports_reasoning_effort", False)
    arg = args.strip().lower()
    if not arg:
        status = "supported" if supported else f"{C.DIM}(current model ignores this){C.RESET}"
        return (
            f"  reasoning effort: {C.BOLD}{agent.cfg.reasoning_effort}{C.RESET}  {status}\n"
            f"  {C.DIM}valid: {', '.join(REASONING_EFFORTS)}{C.RESET}"
        )
    if arg not in REASONING_EFFORTS:
        return f"{C.RED}● invalid level: {arg}. Use one of: {', '.join(REASONING_EFFORTS)}{C.RESET}"
    agent.cfg.reasoning_effort = arg
    agent.cfg.save()
    if not supported:
        return (
            f"{C.GREEN}● reasoning effort set to {arg}{C.RESET}  "
            f"{C.DIM}(current model {agent.cfg.model} doesn't support it — saved for when you switch){C.RESET}"
        )
    return f"{C.GREEN}● reasoning effort set to {arg}{C.RESET}"


def _fmt_quota_lines(cfg) -> list[str]:
    """Return formatted lines for the live crof.ai subscription quota, or an error line."""
    try:
        data = api.get_usage(cfg)
    except api.APIError as e:
        return [f"  {C.DIM}live quota:      (unavailable: {e}){C.RESET}"]
    usable = data.get("usable_requests")
    plan = data.get("requests_plan")
    credits = data.get("credits")
    lines = []
    if usable is not None and plan is not None:
        used = max(plan - usable, 0)
        lines.append(f"  usable requests: {usable:g} / {plan} {C.DIM}(used {used:g}){C.RESET}")
    elif usable is not None:
        lines.append(f"  usable requests: {usable:g}")
    if credits is not None:
        lines.append(f"  credits:         {credits}")
    return lines or [f"  {C.DIM}live quota:      (no data){C.RESET}"]


def cmd_cost(agent, _args: str) -> str:
    u = agent.session.usage
    est_tokens = agent.session.estimated_tokens()
    ctx = agent.session.context_length
    pct = 100.0 * est_tokens / ctx if ctx else 0
    mult = model_multiplier(agent.cfg.model)
    effective = u.requests * mult
    context_line = (
        f"  context (~est):  {est_tokens:,} / {ctx:,} tokens ({pct:.0f}%)"
    )
    info = api.get_model_info(agent.cfg, agent.cfg.model) or {}
    re_tag = (
        f"  {C.DIM}reasoning: {agent.cfg.reasoning_effort}{C.RESET}"
        if info.get("supports_reasoning_effort") else ""
    )
    lines = [
        f"{C.BOLD}Session{C.RESET}",
        f"  model:           {agent.cfg.model} {C.DIM}({mult:g}x){C.RESET}{re_tag}",
        f"  requests:        {u.requests} {C.DIM}(~{effective:g} effective){C.RESET}",
        f"  input tokens:    {u.input_tokens:,}",
        f"  output tokens:   {u.output_tokens:,}",
        context_line,
    ]
    cost_line = cost_estimate(u, agent.cfg)
    if cost_line:
        lines.append(f"  estimated cost:  {cost_line}")
    lines.append("")
    lines.append(f"{C.BOLD}crof.ai quota{C.RESET}")
    lines.extend(_fmt_quota_lines(agent.cfg))
    return "\n".join(lines)


def cmd_usage(agent, _args: str) -> str:
    return "\n".join([f"{C.BOLD}crof.ai quota{C.RESET}"] + _fmt_quota_lines(agent.cfg))


def cmd_recall(agent, args: str) -> str:
    """Search the session's append-only log (JSONL) for past context.

    Usage: /recall <query>
    """
    query = args.strip()
    if not query:
        return f"{C.DIM}usage: /recall <query>{C.RESET}"

    entries = agent.session.recall(query)
    if not entries:
        return f"{C.DIM}no matches for '{query}' in jsonl log{C.RESET}"

    lines: list[str] = [f"{C.BOLD}recall ({len(entries)} entries) for: {query}{C.RESET}"]
    for e in entries:
        idx = e.get("i", "?")
        role = e.get("role", "?")
        matched = e.pop("_matched", False)
        marker = f"{C.GREEN}>" if matched else " "
        text = ""
        if role == "tool_call":
            text = f"tool:{display_name(e.get('tool_name','?'))}(...)"
        elif role == "tool_result":
            c = e.get("content", "")
            text = (c[:200] + "...") if len(c) > 200 else c
        else:
            c = e.get("content", "")
            text = (c[:200] + "...") if len(c) > 200 else c
        text = text.replace("\n", " ")

        if matched:
            lines.append(f"  {marker}{C.RESET} #{idx} [{role}] {C.BOLD}{text}{C.RESET}")
        else:
            lines.append(f"  {marker} #{idx} [{role}] {C.DIM}{text}{C.RESET}")
    return "\n".join(lines)


def cmd_sessions(agent, _args: str) -> str:
    """Interactive session picker. Lists saved sessions with metadata
    and lets the user choose one to resume.
    """
    summaries = Session.list_summaries()
    if not summaries:
        return f"{C.DIM}no saved sessions{C.RESET}"

    # If it's a TTY and the renderer supports an interactive picker, use it.
    try:
        picked = agent.renderer.prompt_session_choice(summaries, agent.session.id)
    except NotImplementedError:
        picked = None

    if not picked:
        return ""
    if picked == agent.session.id:
        return f"{C.DIM}(already active: {picked}){C.RESET}"

    try:
        agent.session = Session.load(picked)
        agent._load_model_info()
    except FileNotFoundError:
        return f"{C.RED}● session not found: {picked}{C.RESET}"
    except Exception as e:
        return f"{C.RED}● failed to load: {e}{C.RESET}"
    return f"{C.GREEN}● resumed {picked} ({len(agent.session.messages)} messages){C.RESET}"


def cmd_compact(agent, _args: str) -> str:
    from crof_code.compactor import compact

    msgs = agent.session.messages
    if len(msgs) <= 4:
        return f"{C.DIM}nothing to compact yet{C.RESET}"
    keep = 6
    older_count = len(msgs) - min(keep, len(msgs))
    if older_count <= 0:
        return f"{C.DIM}nothing to compact{C.RESET}"

    summary_text = compact(msgs, previous_summary=agent.session.compaction_summary or None)
    agent.session.compact_with_summary(summary_text)
    return f"{C.GREEN}● compacted {older_count} older message(s)  {C.DIM}(algorithmic, 0 tokens){C.RESET}"


def cmd_history(agent, _args: str) -> str:
    ids = Session.list_saved()
    if not ids:
        return f"{C.DIM}no saved sessions{C.RESET}"
    out = [f"{C.BOLD}saved sessions{C.RESET}"]
    for sid in ids[-20:]:
        marker = " (current)" if sid == agent.session.id else ""
        out.append(f"  {sid}{marker}")
    return "\n".join(out)


def cmd_load(agent, args: str) -> str:
    sid = args.strip()
    if not sid:
        return f"{C.DIM}usage: /load <session_id>{C.RESET}"
    try:
        agent.session = Session.load(sid)
    except FileNotFoundError:
        return f"{C.RED}● session not found: {sid}{C.RESET}"
    except Exception as e:
        return f"{C.RED}● failed to load: {e}{C.RESET}"
    return f"{C.GREEN}● loaded {sid} ({len(agent.session.messages)} messages){C.RESET}"


def cmd_save(agent, _args: str) -> str:
    path = agent.session.save()
    return f"{C.GREEN}● saved to {path}{C.RESET}"


CROF_MD_TEMPLATE = """# CROF.md

This file is auto-loaded by `crof code` as project context.

## Project overview
<short description of what this project does>

## Code style
<conventions, linting, formatters>

## Useful commands
- build:
- test:
- lint:

## Notes for the agent
- Prefer surgical edits.
- Ask before destructive actions.
"""


def cmd_init(agent, _args: str) -> str:
    target = Path(agent.ctx.cwd) / "CROF.md"
    if target.exists():
        return f"{C.DIM}CROF.md already exists at {target}{C.RESET}"
    target.write_text(CROF_MD_TEMPLATE)
    return f"{C.GREEN}● wrote {target}{C.RESET}"


def cmd_todos(agent, _args: str) -> str:
    return render_todos(agent.ctx.todos) or f"{C.DIM}(no todos){C.RESET}"


def cmd_improve(agent, args: str) -> str:
    """Refine a prompt to be clearer and more specific.

    Usage: /improve <prompt>
    If no prompt is provided, the last user message is re-improved.
    """
    prompt = args.strip()
    if not prompt:
        return f"{C.RED}● usage: /improve <prompt>{C.RESET}"
    try:
        improved = _improve_prompt(agent.cfg, prompt)
    except ValueError:
        return f"{C.RED}● prompt is empty{C.RESET}"
    except api.APIError as e:
        return f"{C.RED}● API error: {e}{C.RESET}"
    if not improved:
        return f"{C.RED}● enhancement returned empty result{C.RESET}"

    # Store the enhanced text so the UI layer (TUI or REPL) can inject it into
    # the input bar for review/editing before sending.
    _pending_improved_text[0] = improved

    lines = [
        f"{C.CYAN}── original ──{C.RESET}",
        f"  {prompt}",
        "",
        f"{C.GREEN}── enhanced ──{C.RESET}",
        f"  {improved}",
        "",
        f"{C.DIM}You can now edit and send the enhanced prompt above.{C.RESET}",
    ]
    return "\n".join(lines)


def cmd_mcp(agent, args: str) -> str:
    parts = shlex.split(args) if args.strip() else []
    sub = (parts[0] if parts else "list").lower()
    rest = parts[1:]

    if sub in ("help", "?"):
        return MCP_HELP
    if sub == "list":
        return _mcp_list(agent)
    if sub == "tools":
        return _mcp_tools(agent, rest)
    if sub == "resources":
        return _mcp_resources(agent, rest)
    if sub == "prompts":
        return _mcp_prompts(agent, rest)
    if sub == "reload":
        agent.mcp.reload()
        return _mcp_list(agent)
    if sub == "add":
        return _mcp_add(agent, rest)
    if sub in ("remove", "rm", "delete"):
        return _mcp_remove(agent, rest)
    return f"{C.RED}● unknown /mcp subcommand: {sub}{C.RESET}\n{MCP_HELP}"


def _mcp_list(agent) -> str:
    lines = [f"{C.BOLD}MCP servers{C.RESET}  {C.DIM}({MCP_CONFIG_PATH}){C.RESET}"]
    if not agent.mcp.servers and not agent.mcp.config_errors:
        lines.append(f"  {C.DIM}(none configured — try `/mcp add <name> --url ...`){C.RESET}")
    for line in agent.mcp.summary():
        lines.append(line)
    for err in agent.mcp.config_errors:
        lines.append(f"  {C.RED}config error: {err}{C.RESET}")
    return "\n".join(lines)


def _mcp_tools(agent, rest: list[str]) -> str:
    want = rest[0] if rest else None
    out = []
    for srv_name, srv in agent.mcp.servers.items():
        if want and srv_name != want:
            continue
        if not srv.running:
            continue
        out.append(f"{C.BOLD}{srv_name}{C.RESET}")
        if not srv.tools:
            out.append(f"  {C.DIM}(no tools){C.RESET}")
        for t in srv.tools:
            desc = (t.get("description") or "").splitlines()[0][:90]
            out.append(f"  {C.CYAN}{t.get('name','')}{C.RESET}  {C.DIM}{desc}{C.RESET}")
    return "\n".join(out) or f"{C.DIM}(no tools){C.RESET}"


def _mcp_resources(agent, rest: list[str]) -> str:
    want = rest[0] if rest else None
    out = []
    for srv_name, srv in agent.mcp.servers.items():
        if want and srv_name != want:
            continue
        if not srv.running:
            continue
        if not (srv.resources or srv.resource_templates):
            continue
        out.append(f"{C.BOLD}{srv_name}{C.RESET}")
        for r in srv.resources:
            out.append(f"  {C.CYAN}{r.get('uri','')}{C.RESET}  {C.DIM}{r.get('name','')} — {r.get('mimeType','')}{C.RESET}")
        for r in srv.resource_templates:
            out.append(f"  {C.CYAN}{r.get('uriTemplate','')}{C.RESET}  {C.DIM}(template) {r.get('name','')}{C.RESET}")
    return "\n".join(out) or f"{C.DIM}(no resources){C.RESET}"


def _mcp_prompts(agent, rest: list[str]) -> str:
    want = rest[0] if rest else None
    out = []
    for srv_name, srv in agent.mcp.servers.items():
        if want and srv_name != want:
            continue
        if not srv.running:
            continue
        if not srv.prompts:
            continue
        out.append(f"{C.BOLD}{srv_name}{C.RESET}")
        for p in srv.prompts:
            desc = (p.get("description") or "").splitlines()[0][:90]
            out.append(f"  {C.CYAN}{p.get('name','')}{C.RESET}  {C.DIM}{desc}{C.RESET}")
    return "\n".join(out) or f"{C.DIM}(no prompts){C.RESET}"


def _parse_mcp_add_flags(argv: list[str]) -> tuple[str | None, dict, str | None]:
    """Returns (name, entry, error)."""
    name = None
    transport = None
    url = None
    headers: dict = {}
    command = None
    cmd_args: list = []
    env_vars: dict = {}
    cwd = None
    timeout = None
    disabled = False

    i = 0
    while i < len(argv):
        a = argv[i]
        if not a.startswith("-") and name is None:
            name = a
            i += 1
            continue

        def need():
            nonlocal i
            if i + 1 >= len(argv):
                raise ValueError(f"missing value for {argv[i]}")
            i += 1
            return argv[i]

        try:
            if a == "--transport":
                transport = need()
            elif a == "--url":
                url = need()
            elif a in ("--header", "-H"):
                kv = need()
                k, sep, v = kv.partition(":")
                if not sep:
                    return None, {}, f"invalid header (need 'Key: Value'): {kv}"
                headers[k.strip()] = v.strip()
            elif a == "--command":
                command = need()
            elif a in ("--arg", "-a"):
                cmd_args.append(need())
            elif a in ("--env", "-e"):
                kv = need()
                k, sep, v = kv.partition("=")
                if not sep:
                    return None, {}, f"invalid env (need 'KEY=VAL'): {kv}"
                env_vars[k.strip()] = v.strip()
            elif a == "--cwd":
                cwd = need()
            elif a == "--timeout":
                timeout = float(need())
            elif a == "--disabled":
                disabled = True
            else:
                return None, {}, f"unknown flag: {a}"
        except ValueError as e:
            return None, {}, str(e)
        i += 1

    if not name:
        return None, {}, "missing server name"
    if not transport:
        transport = "http" if url else "stdio"
    if transport == "http" and not url:
        return None, {}, "--url required for http transport"
    if transport == "stdio" and not command:
        return None, {}, "--command required for stdio transport"

    entry: dict = {"transport": transport}
    if transport == "http":
        entry["url"] = url
        if headers:
            entry["headers"] = headers
    else:
        entry["command"] = command
        if cmd_args:
            entry["args"] = cmd_args
        if env_vars:
            entry["env"] = env_vars
        if cwd:
            entry["cwd"] = cwd
    if timeout is not None:
        entry["timeout"] = timeout
    if disabled:
        entry["disabled"] = True
    return name, entry, None


def _mcp_add(agent, rest: list[str]) -> str:
    name, entry, err = _parse_mcp_add_flags(rest)
    if err:
        return f"{C.RED}● {err}{C.RESET}\n{MCP_HELP}"
    write_server_entry(name, entry)
    agent.mcp.reload()
    srv = agent.mcp.servers.get(name)
    if srv and srv.running:
        return (
            f"{C.GREEN}● installed {name}{C.RESET} "
            f"{C.DIM}({len(srv.tools)} tools, {len(srv.resources)} resources, "
            f"{len(srv.prompts)} prompts){C.RESET}"
        )
    err_text = srv.error if srv and srv.error else "unknown failure"
    return f"{C.YELLOW}● saved {name} to config but server failed to start: {err_text}{C.RESET}"


def _mcp_remove(agent, rest: list[str]) -> str:
    if not rest:
        return f"{C.RED}● usage: /mcp remove <name>{C.RESET}"
    name = rest[0]
    if not remove_server_entry(name):
        return f"{C.RED}● not in config: {name}{C.RESET}"
    agent.mcp.reload()
    return f"{C.GREEN}● removed {name}{C.RESET}"


def cmd_prompt(agent, args: str) -> str:
    """`/prompt <server>/<name> [arg=val ...]` — fetch an MCP prompt and inject as user msg."""
    parts = shlex.split(args) if args.strip() else []
    if not parts:
        return f"{C.RED}● usage: /prompt <server>/<name> [k=v ...]{C.RESET}"
    target = parts[0]
    rest = parts[1:]
    if "/" not in target:
        return f"{C.RED}● expected <server>/<name>, got {target}{C.RESET}"
    srv_name, prompt_name = target.split("/", 1)
    srv = agent.mcp.servers.get(srv_name)
    if not srv or not srv.running:
        return f"{C.RED}● server not running: {srv_name}{C.RESET}"
    kwargs = {}
    for kv in rest:
        k, sep, v = kv.partition("=")
        if not sep:
            return f"{C.RED}● bad arg (need k=v): {kv}{C.RESET}"
        kwargs[k.strip()] = v.strip()
    result = srv.get_prompt(prompt_name, kwargs)
    if "error" in result:
        return f"{C.RED}● {result['error']}{C.RESET}"
    msgs = result.get("messages") or []
    chunks = []
    for m in msgs:
        content = m.get("content")
        if isinstance(content, str):
            chunks.append(content)
        elif isinstance(content, dict) and content.get("type") == "text":
            chunks.append(content.get("text", ""))
    text = "\n\n".join(chunks).strip()
    if not text:
        return f"{C.DIM}(empty prompt){C.RESET}"
    agent.session.messages.append({"role": "user", "content": text})
    return f"{C.GREEN}● injected prompt {srv_name}/{prompt_name} ({len(text)} chars){C.RESET}"


def cmd_yolo(agent, args: str) -> str:
    arg = args.strip().lower()
    if arg in ("on", "true", "1", "yes"):
        new = True
    elif arg in ("off", "false", "0", "no"):
        new = False
    elif arg == "":
        new = not agent.ctx.yolo
    else:
        return f"{C.RED}● usage: /yolo [on|off]{C.RESET}"

    agent.ctx.yolo = new
    if new:
        return (
            f"{C.RED}{C.BOLD}● YOLO mode ENABLED{C.RESET}{C.RED} — risky commands "
            f"(rm -rf, sudo, git push --force, ...) will run without confirmation.{C.RESET}"
        )
    return f"{C.GREEN}● YOLO mode disabled{C.RESET}"


def cmd_plan(agent, args: str) -> str:
    arg = args.strip().lower()
    if arg in ("on", "true", "1", "yes"):
        new = True
    elif arg in ("off", "false", "0", "no"):
        new = False
    elif arg == "":
        new = not agent.ctx.plan_mode
    else:
        return f"{C.RED}● usage: /plan [on|off]{C.RESET}"

    agent.ctx.plan_mode = new
    if new:
        return (
            f"{C.MAGENTA}{C.BOLD}● PLAN mode ENABLED{C.RESET}{C.MAGENTA} — "
            f"write/edit/multi_edit/bash are disabled. Press Tab to exit.{C.RESET}"
        )
    return f"{C.GREEN}● PLAN mode disabled{C.RESET}"


def cmd_skills(agent, _args: str) -> str:
    if not agent.skills:
        return (
            f"{C.DIM}no skills found.{C.RESET}\n"
            f"  searched: ~/.claude/skills, ~/.agents/skills, ~/.crof/skills\n"
            f"            <cwd>/.claude/skills, <cwd>/.agents/skills, <cwd>/.crof/skills\n"
            f"  create one with: {C.CYAN}/skill new <name>{C.RESET}"
        )
    out = [f"{C.BOLD}Skills{C.RESET}"]
    for name in sorted(agent.skills.keys()):
        s = agent.skills[name]
        scope_tag = f"{C.DIM}[{s.scope}:{s.source}]{C.RESET}"
        desc = s.description or f"{C.DIM}(no description){C.RESET}"
        out.append(f"  {C.CYAN}{name}{C.RESET} {scope_tag}  {desc}")
    return "\n".join(out)


def cmd_skill(agent, args: str) -> str:
    parts = shlex.split(args) if args.strip() else []
    if not parts or parts[0] in ("help", "?"):
        return SKILL_HELP
    sub = parts[0].lower()
    rest = parts[1:]

    if sub == "reload":
        agent.reload_skills()
        return f"{C.GREEN}● reloaded {len(agent.skills)} skill(s){C.RESET}"

    if sub == "show":
        if not rest:
            return f"{C.RED}● usage: /skill show <name>{C.RESET}"
        skill = agent.skills.get(rest[0])
        if not skill:
            return f"{C.RED}● unknown skill: {rest[0]}{C.RESET}"
        return (
            f"{C.BOLD}{skill.name}{C.RESET} {C.DIM}[{skill.scope}:{skill.source}]  {skill.path}{C.RESET}\n"
            f"{C.DIM}{skill.description}{C.RESET}\n\n"
            f"{skill.body}"
        )

    if sub == "use":
        if not rest:
            return f"{C.RED}● usage: /skill use <name>{C.RESET}"
        skill = agent.skills.get(rest[0])
        if not skill:
            return f"{C.RED}● unknown skill: {rest[0]}{C.RESET}"
        text = skills_mod.render_skill(skill)
        agent.session.messages.append({"role": "user", "content": text})
        return f"{C.GREEN}● injected skill {skill.name} ({len(text)} chars){C.RESET}"

    if sub == "new":
        if not rest:
            return f"{C.RED}● usage: /skill new <name> [--global|--project]{C.RESET}"
        name = rest[0]
        where = "global"
        for flag in rest[1:]:
            if flag == "--project":
                where = "project"
            elif flag == "--global":
                where = "global"
            else:
                return f"{C.RED}● unknown flag: {flag}{C.RESET}"
        path = skills_mod.scaffold_skill(name, where, cwd=Path(agent.cwd))
        agent.reload_skills()
        return f"{C.GREEN}● scaffolded skill {name} ({where}){C.RESET}\n  {path}"

    return f"{C.RED}● unknown /skill subcommand: {sub}{C.RESET}\n{SKILL_HELP}"


def cmd_login(agent, _args: str) -> str:
    onboarding.run(agent.cfg, agent.renderer, change_key=True)
    agent.session.model = agent.cfg.model
    return f"{C.GREEN}● updated{C.RESET}"


def cmd_setup(agent, _args: str) -> str:
    onboarding.run(agent.cfg, agent.renderer, change_key=False)
    agent.session.model = agent.cfg.model
    return f"{C.GREEN}● updated{C.RESET}"


def cmd_lsp(agent, args: str) -> str:
    arg = args.strip().lower()
    if arg == "reload":
        agent.reload_lsp()
        status = agent.lsp.status()
        return f"{C.GREEN}● LSP reloaded{C.RESET}\n" + "\n".join(status)
    return "\n".join(agent.lsp.status())


def cmd_quit(agent, _args: str) -> str:
    return "EXIT"


COMMANDS = {
    "/help": cmd_help, "/?": cmd_help,
    "/clear": cmd_clear,
    "/new": cmd_new,
    "/model": cmd_model,
    "/reasoning": cmd_reasoning, "/effort": cmd_reasoning,
    "/cost": cmd_cost,
    "/usage": cmd_usage,
    "/compact": cmd_compact,
    "/sessions": cmd_sessions,
    "/recall": cmd_recall,
    "/history": cmd_history,
    "/load": cmd_load,
    "/save": cmd_save,
    "/init": cmd_init,
    "/todos": cmd_todos,
    "/yolo": cmd_yolo, "/y": cmd_yolo,
    "/improve": cmd_improve, "/enhance": cmd_improve,
    "/plan": cmd_plan,
    "/mcp": cmd_mcp,
    "/prompt": cmd_prompt,
    "/skills": cmd_skills,
    "/skill": cmd_skill,
    "/login": cmd_login,
    "/setup": cmd_setup,
    "/lsp": cmd_lsp,
    "/quit": cmd_quit, "/q": cmd_quit, "/exit": cmd_quit,
}

# Canonical command → one-line description for the autocomplete menu.
COMMAND_DESCRIPTIONS: dict[str, str] = {
    "/help":    "Show this help",
    "/clear":   "Reset the conversation",
    "/new":     "Start a fresh session",
    "/model":   "Pick or set the model by name",
    "/reasoning": "Show/set reasoning effort (none|low|medium|high)",
    "/cost":    "Show usage and crof.ai quota",
    "/usage":   "Show live crof.ai subscription balance",
    "/compact": "Summarize older turns to free context",
    "/sessions":"List and pick a saved session to resume",
    "/recall":  "Search the session log for past context",
    "/history": "Show recent saved sessions",
    "/load":    "Load a saved session by id",
    "/save":    "Save the current session to disk",
    "/init":    "Create a starter CROF.md project context file",
    "/todos":   "Print the current todo list",
    "/yolo":    "Toggle YOLO mode (skip confirmations)",
    "/plan":    "Toggle plan mode (read-only, Tab also toggles)",
    "/improve": "Refine a prompt to be clearer and more specific",
    "/mcp":     "Manage MCP servers",
    "/prompt":  "Insert an MCP prompt into the conversation",
    "/skills":  "List available skills",
    "/skill":   "Inspect / scaffold / reload skills",
    "/login":   "Change API key and default model",
    "/setup":   "Re-run model picker",
    "/lsp":     "Show LSP server status or reload (/lsp reload)",
    "/quit":    "Exit",
}


def is_command(text: str) -> bool:
    return text.startswith("/")


def dispatch(agent, text: str):
    parts = text.split(maxsplit=1)
    name = parts[0]
    args = parts[1] if len(parts) > 1 else ""
    handler = COMMANDS.get(name)
    if not handler:
        return f"{C.RED}● unknown command: {name}. Try /help{C.RESET}"
    return handler(agent, args)
