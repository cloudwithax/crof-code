"""Prompt improvement via a quick, focused LLM call.

Uses the same model/API key as the main agent but with a minimal system prompt
and no tools — just a bare instruction to rewrite the user's draft into a
clearer, more specific version.  Mirrors the approach used by kilo code's
enhance-prompt feature.
"""

from __future__ import annotations

import re
from crof_code import api
from crof_code.config import Config


INSTRUCTION = (
    "Generate an enhanced version of this prompt (reply with only the enhanced "
    "prompt - no conversation, explanations, lead-in, bullet points, "
    "placeholders, or surrounding quotes):"
)


def clean(text: str) -> str:
    """Strip markdown code fences and surrounding quotes left by the model."""
    text = re.sub(r"^```\w*\n?|```$", "", text).strip()
    # Strip surrounding single/double quotes if present
    m = re.match(r"^(['\"])([\s\S]*)\1$", text)
    if m:
        text = m.group(2).strip()
    return text


def improve(cfg: Config, prompt: str) -> str:
    """Send *prompt* to the LLM for improvement and return the rewritten text.

    Raises ``api.APIError`` on failure.
    """
    if not prompt.strip():
        raise ValueError("prompt is empty")

    result = api.call(
        cfg,
        messages=[{"role": "user", "content": prompt}],
        system=INSTRUCTION,
        tools=[],
    )
    raw = (result.get("message") or {}).get("content") or ""
    return clean(raw)
