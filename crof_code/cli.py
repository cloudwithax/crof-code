"""CLI entry point. Interactive mode launches the Textual TUI; -p uses stdout."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from crof_code import __version__, onboarding, skills as skills_mod
from crof_code.agent import Agent
from crof_code.commands import _parse_mcp_add_flags
from crof_code.config import Config
from crof_code.mcp import MCPManager
from crof_code.mcp.manager import remove_server_entry, write_server_entry
from crof_code.renderer import StdoutRenderer
from crof_code.session import Session


def _parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="crof", description="crof code — a coding agent")
    p.add_argument("--version", action="store_true")
    p.add_argument("--model", help="Override model for this run")
    p.add_argument("--api-url", help="Override API URL for this run")
    p.add_argument("--cwd", help="Working directory (default: current)")
    p.add_argument("--resume", metavar="SESSION_ID", help="Resume a saved session by id")
    p.add_argument("-p", "--print", dest="oneshot", help="Run a single prompt and exit (non-interactive)")
    p.add_argument("--yolo", action="store_true", help="Start in YOLO mode (skip risky-command confirmations)")
    p.add_argument("--plan", action="store_true", help="Start in plan mode (read-only; press Tab to toggle)")
    p.add_argument("--no-mcp", action="store_true", help="Disable MCP servers for this run")
    p.add_argument("--no-tui", action="store_true", help="Force stdout interaction even on a TTY")
    return p.parse_args(argv)


# ---------- mcp / skill non-interactive subcommands ----------

def _mcp_subcommand(argv: list[str]) -> int:
    if not argv or argv[0] in ("help", "-h", "--help"):
        print("usage: crof mcp <list|add|remove|tools|resources|prompts> [...]")
        print("  crof mcp list")
        print("  crof mcp add <name> [--transport stdio|http] [--url URL] [--header K:V]")
        print("                       [--command CMD] [--arg A]... [--env K=V]... [--cwd DIR]")
        print("  crof mcp remove <name>")
        print("  crof mcp tools|resources|prompts [server]")
        return 0
    sub = argv[0]
    rest = argv[1:]

    if sub == "add":
        name, entry, err = _parse_mcp_add_flags(rest)
        if err:
            print(f"error: {err}", file=sys.stderr)
            return 2
        path = write_server_entry(name, entry)
        mgr = MCPManager()
        mgr.start_all()
        srv = mgr.servers.get(name)
        if srv and srv.running:
            print(f"● installed {name}  ({len(srv.tools)} tools, "
                  f"{len(srv.resources)} resources, {len(srv.prompts)} prompts)")
            print(f"  config: {path}")
            mgr.stop_all()
            return 0
        err_text = (srv.error if srv and srv.error else "unknown") if srv else "unknown"
        print(f"● saved {name} to {path}, but server failed to start: {err_text}", file=sys.stderr)
        mgr.stop_all()
        return 1

    if sub in ("remove", "rm"):
        if not rest:
            print("error: name required", file=sys.stderr)
            return 2
        if not remove_server_entry(rest[0]):
            print(f"error: not in config: {rest[0]}", file=sys.stderr)
            return 1
        print(f"● removed {rest[0]}")
        return 0

    if sub in ("list", "tools", "resources", "prompts"):
        mgr = MCPManager()
        mgr.start_all()
        try:
            if sub == "list":
                if not mgr.servers and not mgr.config_errors:
                    print("(no servers configured)")
                for line in mgr.summary():
                    print(line)
                for err in mgr.config_errors:
                    print(f"  config error: {err}")
            else:
                want = rest[0] if rest else None
                for name, srv in mgr.servers.items():
                    if want and name != want:
                        continue
                    if not srv.running:
                        continue
                    items = getattr(srv, sub, [])
                    if not items:
                        continue
                    print(name)
                    for it in items:
                        if sub == "tools":
                            print(f"  {it.get('name','')}  {(it.get('description') or '')[:90]}")
                        elif sub == "resources":
                            print(f"  {it.get('uri','')}  {it.get('name','')}  {it.get('mimeType','')}")
                        else:
                            print(f"  {it.get('name','')}  {(it.get('description') or '')[:90]}")
        finally:
            mgr.stop_all()
        return 0

    print(f"error: unknown subcommand: {sub}", file=sys.stderr)
    return 2


def _skill_subcommand(argv: list[str]) -> int:
    if not argv or argv[0] in ("help", "-h", "--help"):
        print("usage: crof skill <list|new|show> [...]")
        print("  crof skill list")
        print("  crof skill new <name> [--global|--project]")
        print("  crof skill show <name>")
        return 0
    sub = argv[0]
    rest = argv[1:]
    cwd = Path.cwd()

    if sub == "list":
        skills = skills_mod.discover_skills(cwd)
        if not skills:
            print("(no skills found)")
            print("  searched: ~/.claude/skills, ~/.agents/skills, ~/.crof/skills")
            print("            <cwd>/.claude/skills, <cwd>/.agents/skills, <cwd>/.crof/skills")
            return 0
        for name in sorted(skills.keys()):
            s = skills[name]
            desc = s.description or "(no description)"
            print(f"  {name}  [{s.scope}:{s.source}]  {desc}")
        return 0

    if sub == "new":
        if not rest:
            print("error: name required", file=sys.stderr)
            return 2
        name = rest[0]
        where = "global"
        for flag in rest[1:]:
            if flag == "--project":
                where = "project"
            elif flag == "--global":
                where = "global"
            else:
                print(f"error: unknown flag: {flag}", file=sys.stderr)
                return 2
        path = skills_mod.scaffold_skill(name, where, cwd=cwd)
        print(f"● scaffolded {name} ({where})")
        print(f"  {path}")
        return 0

    if sub == "show":
        if not rest:
            print("error: name required", file=sys.stderr)
            return 2
        skills = skills_mod.discover_skills(cwd)
        skill = skills.get(rest[0])
        if not skill:
            print(f"error: unknown skill: {rest[0]}", file=sys.stderr)
            return 1
        print(f"{skill.name}  [{skill.scope}:{skill.source}]  {skill.path}")
        print(skill.description)
        print()
        print(skill.body)
        return 0

    print(f"error: unknown subcommand: {sub}", file=sys.stderr)
    return 2


# ---------- main ----------

def _run_oneshot(cfg: Config, cwd: Path, prompt: str, mcp: MCPManager,
                 yolo: bool, plan: bool, resume_id: str | None) -> int:
    renderer = StdoutRenderer()
    agent = Agent(cfg, cwd, renderer, mcp=mcp)
    if yolo:
        agent.ctx.yolo = True
    if plan:
        agent.ctx.plan_mode = True
    if resume_id:
        try:
            agent.session = Session.load(resume_id)
            agent._load_model_info()
        except FileNotFoundError:
            renderer.error(f"session not found: {resume_id}")
            return 1
    try:
        agent.turn(prompt)
    except KeyboardInterrupt:
        return 130
    return 0


def _run_tui(cfg: Config, cwd: Path, mcp: MCPManager,
             yolo: bool, plan: bool, resume_id: str | None) -> int:
    from crof_code.tui.app import CrofApp

    app = CrofApp(cfg, cwd, mcp, yolo=yolo, plan=plan, resume_id=resume_id)
    app.run()
    return 0


def main(argv: list[str] | None = None) -> int:
    raw = argv if argv is not None else sys.argv[1:]

    if raw and raw[0] == "mcp":
        return _mcp_subcommand(raw[1:])
    if raw and raw[0] == "skill":
        return _skill_subcommand(raw[1:])

    args = _parse_args(raw)

    if args.version:
        print(f"crof-code {__version__}")
        return 0

    cfg = Config.load()
    if args.model:
        cfg.model = args.model
    if args.api_url:
        cfg.api_url = args.api_url

    # First-time setup if no API key. Always via stdout — the TUI hasn't
    # started yet and onboarding wants visible terminal output before launch.
    if onboarding.needed(cfg):
        cfg = onboarding.run(cfg, StdoutRenderer())

    cwd = Path(args.cwd).resolve() if args.cwd else Path.cwd()

    mcp = MCPManager()
    if not args.no_mcp:
        mcp.start_all()

    try:
        if args.oneshot:
            return _run_oneshot(cfg, cwd, args.oneshot, mcp,
                                args.yolo, args.plan, args.resume)

        if args.no_tui or not sys.stdin.isatty() or not sys.stdout.isatty():
            # Fallback to a simple stdout REPL when there's no real terminal.
            return _run_stdout_repl(cfg, cwd, mcp, args.yolo, args.plan, args.resume)

        return _run_tui(cfg, cwd, mcp, args.yolo, args.plan, args.resume)
    finally:
        mcp.stop_all()


# ---------- minimal stdout REPL fallback ----------

def _replay_messages(messages: list) -> None:
    """Print past conversation messages to stdout (for resume / load).

    Renders user, assistant, tool calls, and tool results so the full
    conversation history is visible.
    """
    if not messages:
        return
    from crof_code.ui import C, render_markdown
    i = 0
    while i < len(messages):
        m = messages[i]
        role = m.get("role")
        content = m.get("content")
        tool_calls = m.get("tool_calls") or []

        if role == "user" and isinstance(content, str):
            print(f"\n{C.CYAN}❯{C.RESET} {content}")
            i += 1

        elif role == "assistant":
            if isinstance(content, str) and content:
                print()
                sys.stdout.write(render_markdown(content))
                sys.stdout.write("\n")
            # Render each tool call with its result
            for tc in tool_calls:
                fn = tc.get("function") or {}
                name = fn.get("name", "")
                raw_args = fn.get("arguments") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except json.JSONDecodeError:
                    args = {"_raw": raw_args}
                preview = json.dumps(args)[:80] if not isinstance(args.get("command"), str) else args["command"][:80]
                print(f"\n{C.GREEN}● {name}{C.RESET}{C.DIM}({preview}){C.RESET}")
                # Consume the next tool result
                i += 1
                if i < len(messages) and messages[i].get("role") == "tool":
                    result_content = messages[i].get("content", "")
                    result_str = result_content if isinstance(result_content, str) else json.dumps(result_content)
                    lines = result_str.splitlines() or [""]
                    head = lines[0][:78]
                    if len(lines[0]) > 78:
                        head += "…"
                    extra = f"  (+{len(lines) - 1} lines)" if len(lines) > 1 else ""
                    print(f"  {C.DIM}↳ {head}{extra}{C.RESET}")
            i += 1

        elif role == "tool":
            # Orphan tool result (shouldn't happen but handle gracefully)
            result_str = content if isinstance(content, str) else json.dumps(content or "")
            lines = result_str.splitlines() or [""]
            head = lines[0][:78]
            if len(lines[0]) > 78:
                head += "…"
            extra = f"  (+{len(lines) - 1} lines)" if len(lines) > 1 else ""
            print(f"  {C.DIM}↳ {head}{extra}{C.RESET}")
            i += 1

        else:
            i += 1
    print()


def _run_stdout_repl(cfg: Config, cwd: Path, mcp: MCPManager,
                     yolo: bool, plan: bool, resume_id: str | None) -> int:
    """Used when stdin/stdout isn't a TTY, or --no-tui was passed.

    A bare loop: read a line, dispatch command or turn, repeat. No fancy UI.
    """
    from crof_code.commands import _pending_improved_text, dispatch, is_command

    renderer = StdoutRenderer()
    agent = Agent(cfg, cwd, renderer, mcp=mcp)
    if yolo:
        agent.ctx.yolo = True
    if plan:
        agent.ctx.plan_mode = True
    if resume_id:
        try:
            agent.session = Session.load(resume_id)
            agent._load_model_info()
        except FileNotFoundError:
            renderer.error(f"session not found: {resume_id}")
            return 1

    print(f"crof code  · {cfg.model}  · {cwd}")
    print("(stdout mode — TUI unavailable. /help for commands, /q to quit)")

    _replay_messages(agent.session.messages)

    while True:
        try:
            line = input("❯ ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        if is_command(line):
            result = dispatch(agent, line)
            if result == "EXIT":
                break
            if result:
                # /new and /clear: clear the terminal then re-print the banner.
                cmd_name = line.split(maxsplit=1)[0]
                if cmd_name in ("/new", "/clear"):
                    print("\033[2J\033[H", end="", flush=True)
                    print(f"crof code  · {cfg.model}  · {cwd}")
                    print("(stdout mode — TUI unavailable. /help for commands, /q to quit)")
                elif cmd_name in ("/load", "/sessions"):
                    _replay_messages(agent.session.messages)
                elif cmd_name in ("/improve", "/enhance"):
                    improved = _pending_improved_text[0]
                    _pending_improved_text[0] = ""
                    if improved:
                        print("Enhanced prompt (press Enter to use or type a new one):")
                        # Offer the enhanced text as the next input via readline,
                        # then clean up the hook so it only fires once.
                        try:
                            import readline
                            def _inject():
                                readline.insert_text(improved)
                                readline.set_startup_hook()
                            readline.set_startup_hook(_inject)
                        except ImportError:
                            pass
                print(result)
            continue
        try:
            agent.turn(line)
        except KeyboardInterrupt:
            print("\n● interrupted")
            continue

    if agent.session.messages:
        try:
            path = agent.session.save()
            print(f"● session saved: {path}")
        except Exception:
            pass
    return 0
