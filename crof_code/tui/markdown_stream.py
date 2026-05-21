"""Streaming-safe markdown balancer.

When a model streams `**hello`, a strict markdown parser shows two literal
asterisks because the bold token isn't closed yet. Vercel's `streamdown`
solves this by auto-closing unfinished tokens on every render, so the
in-flight text shows as **hello** the moment the first `**` lands.

This module does the same thing in pure-Python. We balance:

  - fenced code blocks      ```
  - inline code             `
  - bold                    **
  - italic underscore-pair  __
  - strikethrough           ~~
  - bold (single asterisk)  *      ← only outside ** pairs
  - italic single underscore _

Content *inside* a code block is left untouched.

Caveats: the counter is naive — it doesn't track which `**` opens vs.
which closes. For pathological inputs (interleaved styles, stray
asterisks in prose) it can produce briefly-wrong rendering. The error
self-corrects as soon as the next token arrives, which is the same
trade-off `streamdown` makes.
"""

from __future__ import annotations


def balance(text: str) -> str:
    """Return `text` with any unfinished markdown tokens closed."""
    if not text:
        return text

    # ---- 1) Code fences (```). Split alternates: outside / inside / outside / ...
    parts = text.split("```")
    rebuilt: list[str] = []
    for i, part in enumerate(parts):
        if i % 2 == 0:
            rebuilt.append(_balance_inline(part))
        else:
            rebuilt.append(part)
    out = "```".join(rebuilt)

    # Odd number of segments means we ended inside a fence — close it.
    if len(parts) % 2 == 0:
        out += "\n```"
    return out


def _balance_inline(text: str) -> str:
    """Balance everything that lives outside fenced code blocks."""
    # ---- inline code (`...`). Same alternating split as fences.
    pieces = text.split("`")
    if len(pieces) > 1:
        rebuilt: list[str] = []
        for i, p in enumerate(pieces):
            if i % 2 == 0:
                rebuilt.append(_balance_emphasis(p))
            else:
                rebuilt.append(p)
        out = "`".join(rebuilt)
        if len(pieces) % 2 == 0:
            out += "`"
        return out
    return _balance_emphasis(text)


def _balance_emphasis(text: str) -> str:
    """Balance bold/italic/strike markers in a text segment that has no
    code fences and no inline code."""
    out = text

    # Pair markers first (** __ ~~). These don't overlap with each other.
    if out.count("**") % 2 == 1:
        out += "**"
    if out.count("__") % 2 == 1:
        out += "__"
    if out.count("~~") % 2 == 1:
        out += "~~"

    # Single-char markers (* and _) remaining *after* the pairs are removed
    # represent unfinished italic. Count them in the residue so paired
    # markers don't get double-counted.
    residue = (
        out.replace("**", "")
        .replace("__", "")
        .replace("~~", "")
    )
    if residue.count("*") % 2 == 1:
        out += "*"
    if residue.count("_") % 2 == 1:
        out += "_"
    return out
