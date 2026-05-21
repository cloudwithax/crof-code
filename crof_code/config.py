"""Configuration: env vars, persisted user config, model defaults."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, asdict
from pathlib import Path

# crof.ai's OpenAI-compatible endpoint. Returns richer info than the
# Anthropic-compat shim (real streaming usage, reasoning_content, etc.).
DEFAULT_API_URL = "https://crof.ai/v1"

# Default model. Override with CROF_MODEL or /model.
DEFAULT_MODEL = "kimi-k2.6"

DEFAULT_MAX_TOKENS = 8192

# Reasoning effort levels accepted by crof.ai for thinking-capable models.
REASONING_EFFORTS = ("none", "low", "medium", "high")
DEFAULT_REASONING_EFFORT = "medium"

# crof.ai sits behind Cloudflare and 403s any request whose UA looks like a
# scripting library (python-urllib, etc.). Send a plausible browser UA.
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36 crof-code/0.1"
)

# crof.ai's account/billing endpoint.
USAGE_API_URL = "https://crof.ai/usage_api/"
# Models catalog endpoint.
MODELS_API_URL = "https://crof.ai/v1/models"

# Models hidden from the catalog. kimi-k2.5-lightning gets stuck in a
# reasoning loop (burns max_tokens on reasoning_content, emits zero visible
# content) and 500s on non-streaming.
BLOCKED_MODELS: set[str] = {"kimi-k2.5-lightning"}

# Per-model request multipliers (crof.ai subscription billing).
# Models not listed here count as 1.0x.
MODEL_MULTIPLIERS: dict[str, float] = {
    # 2x
    "deepseek-v4-pro-precision": 2.0,
    "mimo-v2.5-pro-precision": 2.0,
    "glm-5.1-precision": 2.0,
    "kimi-k2.6-precision": 2.0,
    # 0.75x
    "deepseek-v4-flash": 0.75,
    "minimax-m2.5": 0.75,
    # 0.5x
    "qwen3.5-9b": 0.5,
    "glm-4.7-flash": 0.5,
    "greg": 0.5,
}


def model_multiplier(model: str) -> float:
    return MODEL_MULTIPLIERS.get(model, 1.0)


CONFIG_DIR = Path.home() / ".crof"
CONFIG_PATH = CONFIG_DIR / "config.json"
SESSIONS_DIR = CONFIG_DIR / "sessions"


@dataclass
class Config:
    api_url: str = DEFAULT_API_URL
    model: str = DEFAULT_MODEL
    max_tokens: int = DEFAULT_MAX_TOKENS
    api_key: str = ""
    # One of REASONING_EFFORTS. Sent on the wire only for models whose
    # /v1/models entry has reasoning_effort: true.
    reasoning_effort: str = DEFAULT_REASONING_EFFORT
    # Optional per-model pricing for cost display: { "model": {"prompt": $/Mtok, "completion": $/Mtok} }
    pricing: dict = field(default_factory=dict)
    # LSP configuration: True = enable all built-ins, False = disable,
    # or a dict of per-server overrides.
    lsp: dict | bool = True

    @classmethod
    def load(cls) -> "Config":
        cfg = cls()
        if CONFIG_PATH.exists():
            try:
                data = json.loads(CONFIG_PATH.read_text())
                for k, v in data.items():
                    if hasattr(cfg, k):
                        setattr(cfg, k, v)
            except Exception:
                pass

        # Migration: the harness switched from the Anthropic-compat shim to the
        # OpenAI-compat endpoint. Drop the old saved URL so existing users pick
        # up the new default rather than 404'ing.
        if "anthropic.nahcrof.com" in cfg.api_url:
            cfg.api_url = DEFAULT_API_URL

        # env overrides
        cfg.api_url = os.environ.get("CROF_API_URL", cfg.api_url)
        cfg.model = os.environ.get("CROF_MODEL", cfg.model)
        cfg.api_key = os.environ.get("CROFAI_API_KEY") or cfg.api_key
        max_tok = os.environ.get("CROF_MAX_TOKENS")
        if max_tok:
            try:
                cfg.max_tokens = int(max_tok)
            except ValueError:
                pass
        env_re = os.environ.get("CROF_REASONING_EFFORT")
        if env_re:
            cfg.reasoning_effort = env_re
        if cfg.reasoning_effort not in REASONING_EFFORTS:
            cfg.reasoning_effort = DEFAULT_REASONING_EFFORT
        return cfg

    def save(self) -> None:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        data = asdict(self)
        CONFIG_PATH.write_text(json.dumps(data, indent=2))
        # Restrict perms since the api_key now lives here.
        try:
            os.chmod(CONFIG_PATH, 0o600)
        except OSError:
            pass
