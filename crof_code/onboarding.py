"""First-time setup: prompt for API key, validate it, pick a default model, save."""

from __future__ import annotations

import sys
from typing import Optional

from crof_code import api
from crof_code.config import CONFIG_PATH, DEFAULT_MODEL, MODEL_MULTIPLIERS, Config
from crof_code.renderer import Renderer
from crof_code.ui import C


WELCOME = f"""
{C.BOLD}{C.MAGENTA}crof{C.RESET} {C.BOLD}code{C.RESET}  {C.DIM}— first-time setup{C.RESET}

Get an API key from {C.CYAN}https://crof.ai{C.RESET}. It looks like {C.DIM}nahcrof_...{C.RESET}
The key will be saved to {C.DIM}{CONFIG_PATH}{C.RESET} with 0600 perms.
"""


def needed(cfg: Config) -> bool:
    return not cfg.api_key


def run(cfg: Config, renderer: Renderer, *, change_key: bool = True) -> Config:
    """Interactive setup. Mutates cfg in place and writes it to disk.

    `renderer` provides the prompts. For TUI it routes to modal screens;
    for the stdout renderer it uses stdin.
    """
    if not sys.stdin.isatty() and isinstance_stdout(renderer):
        # Non-interactive: nothing we can ask. Bail with a hint.
        renderer.error(
            "no API key found. Set CROFAI_API_KEY in your environment "
            "or run `crof` interactively to set it up."
        )
        sys.exit(1)

    renderer.info(WELCOME)

    if change_key:
        _prompt_api_key(cfg, renderer)

    cfg.model = renderer.prompt_model_choice(_fetch_or_fallback(cfg, renderer), cfg.model or DEFAULT_MODEL)
    cfg.save()
    renderer.info(f"  {C.GREEN}● saved {CONFIG_PATH}{C.RESET}")
    renderer.info(f"  {C.DIM}model: {cfg.model}{C.RESET}")
    return cfg


def isinstance_stdout(renderer: Renderer) -> bool:
    from crof_code.renderer import StdoutRenderer

    return isinstance(renderer, StdoutRenderer)


def _prompt_api_key(cfg: Config, renderer: Renderer) -> None:
    while True:
        try:
            key = renderer.prompt_api_key()
        except (EOFError, KeyboardInterrupt):
            sys.exit(130)
        if not key:
            renderer.error("empty key, try again (Ctrl-C to cancel)")
            continue
        cfg.api_key = key
        renderer.info(f"  {C.DIM}verifying…{C.RESET}")
        try:
            data = api.get_usage(cfg)
        except api.APIError as e:
            renderer.error(str(e))
            # On stdout we can ask "try another?" — TUI just loops.
            if isinstance_stdout(renderer):
                try:
                    again = input(f"  {C.DIM}try another key? [Y/n] {C.RESET}").strip().lower()
                except (EOFError, KeyboardInterrupt):
                    sys.exit(1)
                if again in ("n", "no"):
                    sys.exit(1)
            continue
        usable = data.get("usable_requests")
        plan = data.get("requests_plan")
        if usable is not None and plan is not None:
            renderer.info(
                f"  {C.GREEN}● key works{C.RESET} "
                f"{C.DIM}({usable:g}/{plan} requests available){C.RESET}"
            )
        else:
            renderer.info(f"  {C.GREEN}● key works{C.RESET}")
        return


def _fmt_context(n: int) -> str:
    """Format a context-length integer for display (e.g. 262144 → '262k', 1000000 → '1M')."""
    if n >= 1_000_000:
        m = n / 1_000_000
        return f"{m:g}M" if m == int(m) else f"{m:.1f}M"
    return f"{n // 1000}k"


def pick_model_interactive(cfg: Config, renderer: Optional[Renderer] = None) -> str:
    """Stand-alone model picker used by /model and /setup."""
    if renderer is None:
        from crof_code.renderer import StdoutRenderer

        renderer = StdoutRenderer()
    models = _fetch_or_fallback(cfg, renderer)
    return renderer.prompt_model_choice(models, cfg.model or DEFAULT_MODEL)


def _fetch_or_fallback(cfg: Config, renderer: Renderer) -> list[dict]:
    try:
        items = api.list_models(cfg)
        if items:
            return items
    except api.APIError as e:
        renderer.info(f"  {C.DIM}(couldn't fetch live model list: {e}){C.RESET}")
    ids = set(MODEL_MULTIPLIERS.keys()) | {DEFAULT_MODEL}
    return [{"id": mid, "name": mid} for mid in sorted(ids)]


# ---------- stdin picker used by StdoutRenderer ----------

def _pick_from_stdin(models: list[dict], default_id: str) -> str:
    """The original interactive picker. Lives here so the StdoutRenderer
    can reuse it without re-importing onboarding logic."""

    groups: dict[float, list[dict]] = {}
    for m in models:
        mult = MODEL_MULTIPLIERS.get(m["id"], 1.0)
        groups.setdefault(mult, []).append(m)

    print(f"\n  {C.BOLD}Pick a default model{C.RESET} {C.DIM}({len(models)} available){C.RESET}")

    numbered: list[dict] = []
    for mult in sorted(groups.keys()):
        label = f"{mult:g}x"
        color = C.GREY if mult < 1 else (C.YELLOW if mult > 1 else C.CYAN)
        print(f"\n  {color}{label}{C.RESET}")
        for m in sorted(groups[mult], key=lambda x: x["id"]):
            numbered.append(m)
            idx = len(numbered)
            mid = m["id"]
            display_name = m.get("name") or mid
            marker = f"  {C.YELLOW}← current default{C.RESET}" if mid == default_id else ""
            ctx = m.get("context_length")
            ctx_str = _fmt_context(ctx) if isinstance(ctx, int) and ctx >= 1000 else ""
            ctx_tag = f"  {C.DIM}{ctx_str}{C.RESET}" if ctx_str else ""
            print(f"    {C.CYAN}{idx:>2}){C.RESET} {C.BOLD}{mid}{C.RESET}{ctx_tag}  {C.DIM}{display_name}{C.RESET}{marker}")

    default_idx = next((i + 1 for i, m in enumerate(numbered) if m["id"] == default_id), 1)

    print()
    while True:
        try:
            raw = input(
                f"  {C.BOLD}choice{C.RESET} {C.DIM}[1-{len(numbered)}, "
                f"Enter = {default_idx}: {numbered[default_idx - 1]['id']}]{C.RESET}: "
            ).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            sys.exit(130)
        if not raw:
            return numbered[default_idx - 1]["id"]
        try:
            idx = int(raw)
        except ValueError:
            print(f"  {C.RED}● enter a number{C.RESET}")
            continue
        if 1 <= idx <= len(numbered):
            return numbered[idx - 1]["id"]
        print(f"  {C.RED}● out of range (1-{len(numbered)}){C.RESET}")
