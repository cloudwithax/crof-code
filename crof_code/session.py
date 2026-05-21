"""Session: transcript, usage tracking, persistence, compaction."""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path

from crof_code.config import Config, SESSIONS_DIR

# Approx chars per token for cheap, no-tokenizer estimates.
CHARS_PER_TOKEN = 4

# Fallback threshold when the model isn't in the /v1/models catalog.
DEFAULT_CONTEXT_LENGTH = 200_000

# How many recent messages to keep verbatim when compacting.
KEEP_RECENT = 6


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    requests: int = 0

    def add(self, u: dict) -> None:
        self.input_tokens += int(u.get("input_tokens", 0))
        self.output_tokens += int(u.get("output_tokens", 0))
        self.requests += 1


@dataclass
class Session:
    id: str = field(default_factory=lambda: time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6])
    model: str = ""
    started_at: float = field(default_factory=time.time)
    messages: list = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    context_length: int = DEFAULT_CONTEXT_LENGTH
    # Previous compaction summary text (for merge with next compaction).
    compaction_summary: str = ""
    # Live streaming estimate — char count of the in-flight assistant response,
    # added to estimated_tokens() so the footer updates in real time.
    live_streaming_chars: int = 0
    # message-index → git SHA from the shadow session repo (see session_git).
    # Recorded right before each user turn is processed so a revert can
    # restore files to the state when that prompt was sent.
    snapshots: dict[int, str] = field(default_factory=dict)

    # ---- token estimation ----

    def estimated_tokens(self) -> int:
        chars = 0
        for m in self.messages:
            content = m.get("content")
            if isinstance(content, str):
                chars += len(content)
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                chars += len(fn.get("name") or "")
                chars += len(fn.get("arguments") or "")
        # Include in-flight streaming chars for real-time footer updates.
        chars += self.live_streaming_chars
        return chars // CHARS_PER_TOKEN

    def compact_threshold(self) -> int:
        """80 % of the model's context window."""
        return int(self.context_length * 0.8)

    def should_compact(self) -> bool:
        return self.estimated_tokens() > self.compact_threshold()

    # ---- persistence ----

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "model": self.model,
            "started_at": self.started_at,
            "messages": self.messages,
            "usage": asdict(self.usage),
            "context_length": self.context_length,
            "compaction_summary": self.compaction_summary,
            # JSON object keys are strings — convert back to int on load.
            "snapshots": {str(k): v for k, v in self.snapshots.items()},
        }

    def save(self) -> Path:
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        path = SESSIONS_DIR / f"{self.id}.json"
        path.write_text(json.dumps(self.to_dict(), indent=2))
        return path

    @classmethod
    def load(cls, session_id: str) -> "Session":
        path = SESSIONS_DIR / f"{session_id}.json"
        data = json.loads(path.read_text())
        s = cls(
            id=data["id"], model=data.get("model", ""),
            started_at=data.get("started_at", time.time()),
            messages=data.get("messages", []),
            context_length=data.get("context_length", DEFAULT_CONTEXT_LENGTH),
            compaction_summary=data.get("compaction_summary", ""),
            snapshots={int(k): v for k, v in (data.get("snapshots") or {}).items()},
        )
        u = data.get("usage", {})
        s.usage = Usage(
            input_tokens=u.get("input_tokens", 0),
            output_tokens=u.get("output_tokens", 0),
            requests=u.get("requests", 0),
        )
        # Backfill JSONL log if it doesn't exist yet (upgrade from pre-JSONL save).
        if not s.jsonl_path.exists() and s.messages:
            for m in s.messages:
                s.log_message(m)
        return s

    @staticmethod
    def list_saved() -> list[str]:
        if not SESSIONS_DIR.exists():
            return []
        return sorted((p.stem for p in SESSIONS_DIR.glob("*.json")), reverse=True)

    @staticmethod
    def list_summaries() -> list[dict]:
        """Read lightweight metadata from all saved sessions (no full message bodies)."""
        if not SESSIONS_DIR.exists():
            return []
        summaries: list[dict] = []
        for p in sorted(SESSIONS_DIR.glob("*.json"), reverse=True):
            try:
                with p.open("r", encoding="utf-8") as f:
                    data = json.load(f)
            except (json.JSONDecodeError, OSError):
                continue
            sid = data.get("id", p.stem)
            started = data.get("started_at", 0.0)
            msg_count = len(data.get("messages", []))
            model = data.get("model", "?")
            # First user message (exclude compaction wrapper) for a preview
            preview = ""
            for m in data.get("messages", []):
                if m.get("role") == "user":
                    c = m.get("content", "")
                    if isinstance(c, str) and not c.startswith("[Prior conversation compacted]"):
                        preview = c[:120]
                        break
                    elif isinstance(c, list):
                        for b in c:
                            if isinstance(b, dict) and b.get("type") == "text":
                                t = b.get("text", "").strip()
                                if t:
                                    preview = t[:120]
                                    break
                        if preview:
                            break
            summaries.append({
                "id": sid,
                "model": model,
                "messages": msg_count,
                "started_at": started,
                "preview": preview,
                "date": time.strftime(
                    "%b %d %H:%M",
                    time.localtime(started),
                ) if started else "?",
            })
        return summaries

    # ---- jsonl log (append-only, lossless) ----

    @property
    def jsonl_path(self) -> Path:
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        return SESSIONS_DIR / f"{self.id}.jsonl"

    def _jsonl_entry_count(self) -> int:
        """Return the number of existing entries in the JSONL log (line count)."""
        p = self.jsonl_path
        if not p.exists():
            return 0
        try:
            ret = sum(1 for _ in p.open("rb") if _.strip())
        except OSError:
            return 0
        return ret

    def log_entry(self, entry: dict) -> None:
        """Append one JSON line to the session's append-only JSONL log.

        Each entry is a flattened conversational event with a monotonic
        index, suitable for lossless recall after in-memory compaction.
        """
        idx = self._jsonl_entry_count()
        line = {
            "i": idx,
            "ts": time.time(),
            **entry,
        }
        p = self.jsonl_path
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")

    def log_message(self, msg: dict) -> None:
        """Flatten an OpenAI chat-completion message into one or more JSONL entries."""
        role = msg.get("role", "")
        content = msg.get("content")
        if role == "tool":
            self.log_entry({
                "role": "tool_result",
                "tool_call_id": msg.get("tool_call_id", ""),
                "content": content if isinstance(content, str) else json.dumps(content),
            })
            return
        if isinstance(content, str) and content:
            self.log_entry({"role": role, "content": content})
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            args_raw = fn.get("arguments") or ""
            try:
                args = json.loads(args_raw) if args_raw else {}
            except json.JSONDecodeError:
                args = {"_raw": args_raw}
            self.log_entry({
                "role": "tool_call",
                "tool_call_id": tc.get("id", ""),
                "tool_name": fn.get("name", ""),
                "tool_input": args,
            })

    def jsonl_entries(self) -> list[dict]:
        """Read all entries from the JSONL log. Returns list of dicts."""
        p = self.jsonl_path
        if not p.exists():
            return []
        entries: list[dict] = []
        try:
            with p.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            entries.append(json.loads(line))
                        except json.JSONDecodeError:
                            continue
        except OSError:
            return []
        return entries

    def recall(self, query: str, max_results: int = 20) -> list[dict]:
        """Search the JSONL log for entries matching *query* (case-insensitive).

        Returns matched entries with context (preceding/following entries
        for coherence), similar to pi-vcc's vcc_recall.
        """
        entries = self.jsonl_entries()
        q = query.lower()
        match_indices: list[int] = []
        for i, e in enumerate(entries):
            text = json.dumps(e).lower()
            if q in text:
                match_indices.append(i)

        # Build context windows around matches
        seen: set[int] = set()
        results: list[dict] = []
        for idx in match_indices:
            lo = max(0, idx - 1)
            hi = min(len(entries) - 1, idx + 1)
            for j in range(lo, hi + 1):
                if j not in seen:
                    seen.add(j)
                    entry = dict(entries[j])
                    entry["_matched"] = j == idx
                    results.append(entry)
        return results[:max_results]

    # ---- compaction ----

    def compact_with_summary(self, summary_text: str) -> None:
        """Replace older messages with a synthetic summary, keep recent ones."""
        if len(self.messages) <= KEEP_RECENT:
            return
        recent = self.messages[-KEEP_RECENT:]
        summary_msg = {
            "role": "user",
            "content": (
                "[Prior conversation compacted]\n\n"
                "Summary of earlier turns:\n" + summary_text
            ),
        }
        self.messages = [summary_msg] + recent
        self.compaction_summary = summary_text


def cost_estimate(usage: Usage, cfg: Config) -> str:
    """Return a human-readable cost line, or empty string if no pricing configured."""
    p = cfg.pricing.get(cfg.model)
    if not p:
        return ""
    in_rate = float(p.get("prompt", 0))      # $ per 1M tokens
    out_rate = float(p.get("completion", 0))
    cost = (usage.input_tokens / 1_000_000) * in_rate + (usage.output_tokens / 1_000_000) * out_rate
    return f"${cost:.4f}"
