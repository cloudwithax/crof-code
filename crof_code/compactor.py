"""Algorithmic conversation compaction — zero LLM calls.

Port of the pi-vcc methodology: deterministic, structured, 2–64 ms latency.

Pipeline: normalize → extract sections → build transcript → merge → render.
"""

from __future__ import annotations

import dataclasses
import json
import re
import time
from pathlib import Path
from typing import Iterator

# ---------- data model ----------

MAX_TRANSCRIPT_LINES = 60
MAX_SECTION_LINES = 30
MAX_TEXT_CHARS = 200  # per-message truncation in transcript

# Keep this many recent messages verbatim when compacting.
KEEP_RECENT = 6


@dataclasses.dataclass
class MessageBlock:
    """A single flattened conversational event."""
    role: str          # "user" | "assistant" | "tool_call" | "tool_result"
    content: str       # text content, possibly truncated
    tool_name: str = ""       # non-empty for tool_call blocks
    tool_input: str = ""      # JSON args for tool_call blocks
    tool_result: str = ""     # result text for tool_result blocks


# ---------- step 1: normalize ----------

def _normalize(messages: list) -> list[MessageBlock]:
    """Flatten OpenAI chat-completion messages into uniform blocks.

    Strips system, empty, and noise-only blocks. Pairs each role:"tool"
    message with the preceding tool_call (by tool_call_id) when possible.
    """
    blocks: list[MessageBlock] = []
    # tool_call_id -> index into blocks (the originating tool_call block)
    tool_call_index: dict[str, int] = {}

    for msg in messages:
        role = msg.get("role", "")
        content = msg.get("content")

        # Skip the synthetic compaction wrapper message.
        if isinstance(content, str) and content.startswith("[Prior conversation compacted]"):
            continue

        if role == "user" and isinstance(content, str):
            text = content.strip()
            if text and not _is_noise(text):
                blocks.append(MessageBlock(role="user", content=text))

        elif role == "assistant":
            if isinstance(content, str) and content.strip():
                blocks.append(MessageBlock(role="assistant", content=content.strip()))
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") or {}
                name = fn.get("name", "")
                args = fn.get("arguments") or ""
                blocks.append(MessageBlock(
                    role="tool_call",
                    content="",
                    tool_name=name,
                    tool_input=args,
                ))
                tcid = tc.get("id")
                if tcid:
                    tool_call_index[tcid] = len(blocks) - 1

        elif role == "tool":
            text = (content if isinstance(content, str) else json.dumps(content)).strip()
            if not text:
                continue
            tcid = msg.get("tool_call_id", "")
            target = tool_call_index.get(tcid)
            if target is not None:
                blocks[target].tool_result = text
            elif blocks and blocks[-1].role == "tool_call" and not blocks[-1].tool_result:
                blocks[-1].tool_result = text
            else:
                blocks.append(MessageBlock(role="tool_result", content=text))

    return blocks


_NOISE_WORDS = frozenset({
    "ok", "okay", "done", "yes", "no", "thanks", "ty", "thx", "👍", "✅",
    "sure", "got it", "understood", "gotcha", "cool", "nice", "great",
})


def _is_noise(text: str) -> bool:
    t = text.strip().lower()
    return t in _NOISE_WORDS or len(t) < 3


# ---------- step 2: section extraction ----------

_SYMBOL_RE = re.compile(r'^\s*(?:async\s+)?(?:def|class)\s+(\w+)')
_PREF_RE = re.compile(
    r'\b(always|never|prefer|don\'t\s+\w+|preferably|instead\s+of)\b.*?(?=[.!?]|$)',
    re.IGNORECASE,
)
_GOAL_RE = re.compile(
    r'(?i)(?:goal|aim|purpose|objective|trying\s+to|want\s+to|need\s+to)\b\s*(.*?)(?:[.!?]|$)'
)
_BLOCKER_RE = re.compile(
    r'(?i)(?:blocker|blocked|stuck|issue|problem|bug|doesn\'t\s+work|fails?\s+with|error|traceback)'
)
_EXIT_RE = re.compile(r'\[exit\s+(\d+)\]')


def _extract_goal(blocks: list[MessageBlock]) -> str:
    """Extract session goal from early user messages."""
    goals: list[str] = []
    for blk in blocks:
        if blk.role == "user":
            m = _GOAL_RE.search(blk.content)
            if m:
                goals.append(m.group(1).strip()[:120])
    if not goals and blocks:
        # Fall back to first meaningful user message
        for blk in blocks:
            if blk.role == "user" and len(blk.content) > 10:
                goals.append(blk.content[:120].strip())
                break
    return goals[0] if goals else ""


def _extract_files_and_symbols(blocks: list[MessageBlock]) -> dict[str, set[str]]:
    """Map file path → set of symbols (def/class names) found in its content."""
    files: dict[str, set[str]] = {}
    for blk in blocks:
        if blk.role == "tool_call" and blk.tool_name in ("write", "edit", "multi_edit", "read"):
            try:
                inp = json.loads(blk.tool_input) if blk.tool_input else {}
            except json.JSONDecodeError:
                inp = {}
            path = inp.get("path", "")
            if path:
                files.setdefault(path, set())
                # Extract symbols from the tool_result (content written/read)
                if blk.tool_result:
                    for m in _SYMBOL_RE.finditer(blk.tool_result):
                        files[path].add(m.group(1))
    return files


def _extract_type_catalog(blocks: list[MessageBlock]) -> list[str]:
    """Extract function/class signature lines from modified files."""
    lines: list[str] = []
    seen: set[str] = set()
    for blk in blocks:
        if blk.role == "tool_call" and blk.tool_name in ("write", "edit", "multi_edit"):
            try:
                inp = json.loads(blk.tool_input) if blk.tool_input else {}
            except json.JSONDecodeError:
                inp = {}
            path = inp.get("path", "")
            if not path or not path.endswith(".py"):
                continue
            if blk.tool_result:
                for line in blk.tool_result.splitlines():
                    stripped = line.strip()
                    if _SYMBOL_RE.match(stripped) and stripped not in seen:
                        seen.add(stripped)
                        lines.append(f"{path}:{stripped}")
                        if len(lines) >= MAX_SECTION_LINES:
                            return lines
    return lines


def _extract_outstanding_context(blocks: list[MessageBlock]) -> list[str]:
    """Find errors, non-zero exits, and user-reported blockers."""
    items: list[str] = []
    seen: set[str] = set()

    for blk in blocks:
        if blk.role == "tool_call" and blk.tool_name == "bash" and blk.tool_result:
            m = _EXIT_RE.search(blk.tool_result)
            if m and m.group(1) != "0":
                # Extract the failing command and error lines
                short = blk.tool_result[:300]
                entry = f"[ERROR] exit {m.group(1)}: {short}"
                if entry not in seen:
                    seen.add(entry)
                    items.append(entry)

        if blk.role == "tool_result":
            text = blk.content.lower()
            if any(w in text for w in ("error:", "traceback", "exception", "fail")):
                entry = f"[ERROR] {blk.content[:200]}"
                if entry not in seen:
                    seen.add(entry)
                    items.append(entry)

        if blk.role == "user" and _BLOCKER_RE.search(blk.content):
            entry = f"[WARN] user: {blk.content[:200]}"
            if entry not in seen:
                seen.add(entry)
                items.append(entry)

        if blk.role == "tool_call" and blk.tool_result:
            # Check tool-level errors (tool returns "error:" prefix)
            if blk.tool_result.lower().startswith("error:"):
                entry = f"[ERROR] {blk.tool_name}: {blk.tool_result[:200]}"
                if entry not in seen:
                    seen.add(entry)
                    items.append(entry)

    return items[:MAX_SECTION_LINES]


def _extract_current_status(blocks: list[MessageBlock]) -> str:
    """Determine current focus: last file-modifying action + next steps."""
    last_action = ""
    for blk in reversed(blocks):
        if blk.role == "tool_call" and blk.tool_name in ("write", "edit", "multi_edit"):
            try:
                inp = json.loads(blk.tool_input) if blk.tool_input else {}
            except json.JSONDecodeError:
                inp = {}
            last_action = f"last edit: {inp.get('path', '?')}"
            break
        if blk.role == "tool_call" and blk.tool_name == "bash":
            last_action = f"last cmd: {blk.tool_input[:80]}"
            break

    # Check the last user message for direction
    next_steps = ""
    for blk in reversed(blocks):
        if blk.role == "user" and len(blk.content) > 10:
            next_steps = blk.content[:150]
            break

    parts = [p for p in [last_action, next_steps] if p]
    return " | ".join(parts) if parts else ""


def _extract_preferences(blocks: list[MessageBlock]) -> list[str]:
    """Extract user preferences from user messages."""
    prefs: list[str] = []
    seen: set[str] = set()
    for blk in blocks:
        if blk.role == "user":
            for m in _PREF_RE.finditer(blk.content):
                pref = m.group(0).strip()[:120]
                if pref and pref not in seen:
                    seen.add(pref)
                    prefs.append(pref)
    return prefs[:10]


# ---------- step 3: brief transcript ----------

def _build_transcript(blocks: list[MessageBlock]) -> list[str]:
    """Chronological one-liner transcript, truncated."""
    lines: list[str] = []
    for blk in blocks:
        if blk.role == "user":
            text = blk.content.replace("\n", " ")[:MAX_TEXT_CHARS]
            lines.append(f"user: {text}")
        elif blk.role == "assistant":
            text = blk.content.replace("\n", " ")[:MAX_TEXT_CHARS]
            lines.append(f"asst: {text}")
        elif blk.role == "tool_call":
            args = blk.tool_input[:80].replace("\n", " ")
            lines.append(f"tool:{blk.tool_name}({args})")
        elif blk.role == "tool_result":
            text = blk.content[:MAX_TEXT_CHARS].replace("\n", " ")
            lines.append(f"result: {text}")

    # Rolling window: keep most recent lines
    if len(lines) > MAX_TRANSCRIPT_LINES:
        lines = lines[-MAX_TRANSCRIPT_LINES:]
    return lines


# ---------- step 4: merge ----------

@dataclasses.dataclass
class CompactedSections:
    goal: str = ""
    files_and_symbols: dict[str, set[str]] = dataclasses.field(default_factory=dict)
    type_catalog: list[str] = dataclasses.field(default_factory=list)
    outstanding_context: list[str] = dataclasses.field(default_factory=list)
    current_status: str = ""
    preferences: list[str] = dataclasses.field(default_factory=list)
    transcript: list[str] = dataclasses.field(default_factory=list)
    timestamp: float = 0.0
    message_count: int = 0


_SECTION_PATTERNS = {
    "goal": re.compile(r"\[Session Goal\]\s*(.*?)(?=\n\[|\Z)", re.DOTALL),
    "files_and_symbols": re.compile(r"\[Files And Changes\]\s*(.*?)(?=\n\[|\Z)", re.DOTALL),
    "type_catalog": re.compile(r"\[Type Catalog\]\s*(.*?)(?=\n\[|\Z)", re.DOTALL),
    "outstanding_context": re.compile(r"\[Outstanding Context\]\s*(.*?)(?=\n\[|\Z)", re.DOTALL),
    "current_status": re.compile(r"\[Current Status\]\s*(.*?)(?=\n\[|\Z)", re.DOTALL),
    "preferences": re.compile(r"\[User Preferences\]\s*(.*?)(?=\n\[|\Z)", re.DOTALL),
    "transcript": re.compile(r"\[Brief Transcript\]\s*(.*?)(?=\n\[|\Z)", re.DOTALL),
}


def _parse_previous(text: str) -> CompactedSections:
    """Parse a previous compaction summary into structured data."""
    prev = CompactedSections()
    for key, pat in _SECTION_PATTERNS.items():
        m = pat.search(text)
        if m:
            section_text = m.group(1).strip()
            if key == "goal":
                prev.goal = section_text
            elif key == "files_and_symbols":
                for line in section_text.split("\n"):
                    line = line.strip()
                    if ":" in line:
                        path, _, syms = line.partition(":")
                        prev.files_and_symbols.setdefault(path.strip(), set()).update(
                            s.strip() for s in syms.split(",") if s.strip()
                        )
            elif key == "type_catalog":
                prev.type_catalog = [l.strip() for l in section_text.split("\n") if l.strip()]
            elif key == "outstanding_context":
                prev.outstanding_context = [l.strip() for l in section_text.split("\n") if l.strip()]
            elif key == "current_status":
                prev.current_status = section_text
            elif key == "preferences":
                prev.preferences = [l.strip() for l in section_text.split("\n") if l.strip()]
            elif key == "transcript":
                prev.transcript = [l.strip() for l in section_text.split("\n") if l.strip()]
    return prev


def _merge(current: CompactedSections, previous: CompactedSections | None) -> CompactedSections:
    """Merge current compaction with previous one using pi-vcc merge policy.

    - Sticky (accumulated): goal, preferences
    - Volatile (replaced): outstanding_context, type_catalog, current_status
    - Unique union (accumulated): files_and_symbols
    - Rolling window: transcript
    """
    if previous is None:
        return current

    merged = CompactedSections()

    # Sticky — keep the established goal (prefer previous).
    merged.goal = previous.goal or current.goal

    # Unique union
    merged.files_and_symbols = dict(previous.files_and_symbols)
    for path, syms in current.files_and_symbols.items():
        merged.files_and_symbols.setdefault(path, set()).update(syms)

    # Volatile — replace entirely
    merged.type_catalog = current.type_catalog or previous.type_catalog
    merged.outstanding_context = current.outstanding_context or previous.outstanding_context
    merged.current_status = current.current_status or previous.current_status

    # Sticky — keep all unique preferences
    seen = set(previous.preferences)
    merged.preferences = list(previous.preferences)
    for p in current.preferences:
        if p not in seen:
            seen.add(p)
            merged.preferences.append(p)

    # Rolling window transcript — keep the most recent from current
    merged.transcript = current.transcript or previous.transcript

    merged.timestamp = current.timestamp
    merged.message_count = current.message_count
    return merged


# ---------- step 5: render ----------

def _render(sections: CompactedSections, total_messages: int) -> str:
    """Render sections into bracket-tagged output string."""
    parts: list[str] = []

    if sections.goal:
        parts.append(f"[Session Goal]\n{sections.goal}")

    if sections.files_and_symbols:
        lines: list[str] = []
        for path in sorted(sections.files_and_symbols):
            syms = sections.files_and_symbols[path]
            if syms:
                lines.append(f"  {path}: {', '.join(sorted(syms))}")
            else:
                lines.append(f"  {path}")
        parts.append("[Files And Changes]\n" + "\n".join(lines[:MAX_SECTION_LINES]))

    if sections.type_catalog:
        parts.append("[Type Catalog]\n" + "\n".join(sections.type_catalog[:MAX_SECTION_LINES]))

    if sections.outstanding_context:
        parts.append("[Outstanding Context]\n" + "\n".join(sections.outstanding_context[:MAX_SECTION_LINES]))

    if sections.current_status:
        parts.append(f"[Current Status]\n{sections.current_status}")

    if sections.preferences:
        parts.append("[User Preferences]\n" + "\n".join(sections.preferences[:10]))

    if sections.transcript:
        parts.append("[Brief Transcript]\n" + "\n".join(sections.transcript))

    # Footer
    saved = max(0, total_messages - KEEP_RECENT)
    if saved:
        parts.append(f"--- compacted {saved} messages ({len(sections.transcript)} tlines) ---")

    return "\n\n".join(parts)


# ---------- public API ----------

def compact(messages: list, previous_summary: str | None = None) -> str:
    """Compress older conversation messages into a structured summary.

    No LLM calls — purely algorithmic extraction and formatting.
    Returns bracket-tagged summary text suitable for injection as a user
    message when paired with the KEEP_RECENT most recent messages.
    """
    start = time.perf_counter()

    # Step 1: normalize
    blocks = _normalize(messages)

    # Step 2: extract sections
    goal = _extract_goal(blocks)
    files_and_symbols = _extract_files_and_symbols(blocks)
    type_catalog = _extract_type_catalog(blocks)
    outstanding_context = _extract_outstanding_context(blocks)
    current_status = _extract_current_status(blocks)
    preferences = _extract_preferences(blocks)

    # Step 3: transcript
    transcript = _build_transcript(blocks)

    current = CompactedSections(
        goal=goal,
        files_and_symbols=files_and_symbols,
        type_catalog=type_catalog,
        outstanding_context=outstanding_context,
        current_status=current_status,
        preferences=preferences,
        transcript=transcript,
        timestamp=time.time(),
        message_count=len(messages),
    )

    # Step 4: merge with previous
    previous = _parse_previous(previous_summary) if previous_summary else None
    merged = _merge(current, previous)

    # Step 5: render
    result = _render(merged, len(messages))

    elapsed = (time.perf_counter() - start) * 1000
    result += f"\n(compacted in {elapsed:.0f}ms, {len(messages)} msgs)"

    return result
