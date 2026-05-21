"""Per-model conformance benchmark for the crof.ai OpenAI-compatible endpoint.

Drives `crof_code.api` (the real harness path, not raw HTTP) so failures
identify harness bugs, not protocol bugs we'd never hit in practice.

Probes per model:
  A. streaming smoke   - text-only reply via api.stream + assemble_stream
  B. streaming tool    - tool_call accumulation + JSON args reassembly
  C. tool-result turn  - feed back a role:"tool" message, model finishes
  D. non-streaming     - api.call, sanity-check the alternate code path

For each probe we capture latency, usage (real prompt/completion/reasoning
tokens since the OpenAI endpoint reports them), finish_reason, and any
anomaly. Per-model JSON report + stdout summary.

Run:
    .venv/bin/python bench.py [model1 model2 ...]
"""

from __future__ import annotations

import argparse
import copy
import dataclasses
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from crof_code import api
from crof_code.config import Config


PER_PROBE_TIMEOUT = 60
MAX_TOKENS = 256
OPENAI_FINISH_REASONS = {"stop", "length", "tool_calls", "content_filter"}

SET_COLOR_TOOL = {
    "name": "set_color",
    "description": "Set the active color for the canvas.",
    "input_schema": {
        "type": "object",
        "properties": {"color": {"type": "string"}},
        "required": ["color"],
    },
}


# ---------- per-call config (so we can run in parallel without sharing globals) ----------

def _cfg_for_model(base: Config, model: str) -> Config:
    """A shallow copy of cfg with the model overridden — avoids mutating shared state
    in parallel calls."""
    cfg = copy.copy(base)
    cfg.model = model
    return cfg


# ---------- probes ----------


@dataclasses.dataclass
class ProbeResult:
    ok: bool = False
    latency: float = 0.0
    first_token_latency: float | None = None
    finish_reason: str | None = None
    usage: dict = dataclasses.field(default_factory=dict)
    text: str = ""
    reasoning: str = ""
    tool_calls: list = dataclasses.field(default_factory=list)
    errors: list = dataclasses.field(default_factory=list)


def _iter_events_local(resp):
    """Same SSE parser as api.iter_events, minus the module-level _current_response
    state — safe to run concurrently across threads."""
    for raw in resp:
        line = raw.decode("utf-8", errors="replace").rstrip("\n").rstrip("\r")
        if not line or line.startswith(":") or line.startswith("event:"):
            continue
        if line.startswith("data:"):
            data = line[5:].strip()
            if not data:
                continue
            if data == "[DONE]":
                break
            try:
                yield json.loads(data)
            except json.JSONDecodeError:
                continue


def _run_stream(cfg: Config, messages: list, system: str, tools: list,
                tool_chunk_capture: list | None = None) -> ProbeResult:
    out = ProbeResult()
    start = time.monotonic()
    first_token_at = [None]

    def on_text(d: str):
        if d and first_token_at[0] is None:
            first_token_at[0] = time.monotonic()
        out.text += d or ""

    def on_reasoning(d: str):
        out.reasoning += d or ""

    def on_tool_start(name: str, tcid: str):
        if first_token_at[0] is None:
            first_token_at[0] = time.monotonic()

    try:
        resp = api.open_request(cfg, messages, system, tools, stream=True)
        seen_event_keys: set[str] = set()

        def tee(it):
            for e in it:
                if isinstance(e, dict):
                    if e.get("choices"):
                        seen_event_keys.add("chunk")
                    if e.get("usage"):
                        seen_event_keys.add("usage")
                    if e.get("error"):
                        seen_event_keys.add("error")
                yield e
        result = api.assemble_stream(
            tee(_iter_events_local(resp)),
            on_text=on_text,
            on_tool_start=on_tool_start,
            on_reasoning=on_reasoning,
        )
        try:
            resp.close()
        except Exception:
            pass
        out.finish_reason = result.get("finish_reason")
        out.usage = result.get("usage", {})
        msg = result.get("message") or {}
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            args_raw = fn.get("arguments") or ""
            try:
                args = json.loads(args_raw) if args_raw else {}
                parse_error = None
            except json.JSONDecodeError as e:
                args = {"_raw": args_raw}
                parse_error = str(e)
            out.tool_calls.append({
                "id": tc.get("id"),
                "name": fn.get("name"),
                "arguments": args,
                "raw_arguments": args_raw,
                "parse_error": parse_error,
            })
        if "chunk" not in seen_event_keys:
            out.errors.append("no chunk events received")
        if "usage" not in seen_event_keys:
            out.errors.append("no usage event in stream")
        out.ok = not out.errors
    except api.APIError as e:
        out.errors.append(f"APIError: {e}")
    except Exception as e:
        out.errors.append(f"{type(e).__name__}: {e}")
    out.latency = time.monotonic() - start
    out.first_token_latency = (first_token_at[0] - start) if first_token_at[0] else None
    return out


def _run_call(cfg: Config, messages: list, system: str, tools: list) -> ProbeResult:
    out = ProbeResult()
    start = time.monotonic()
    try:
        result = api.call(cfg, messages, system, tools)
        out.finish_reason = result.get("finish_reason")
        out.usage = result.get("usage", {})
        msg = result.get("message") or {}
        if isinstance(msg.get("content"), str):
            out.text = msg["content"]
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            out.tool_calls.append({
                "id": tc.get("id"),
                "name": fn.get("name"),
                "raw_arguments": fn.get("arguments"),
            })
        out.ok = True
    except api.APIError as e:
        out.errors.append(f"APIError: {e}")
    except Exception as e:
        out.errors.append(f"{type(e).__name__}: {e}")
    out.latency = time.monotonic() - start
    return out


# ---------- classification ----------


def classify(probe: str, r: ProbeResult) -> list[str]:
    issues: list[str] = []
    if r.errors:
        issues.append("error")
        return issues
    if r.finish_reason and r.finish_reason not in OPENAI_FINISH_REASONS:
        issues.append(f"bad_finish_reason:{r.finish_reason}")
    if r.finish_reason is None and probe in ("A", "B", "C"):
        issues.append("missing_finish_reason")

    if probe == "A":
        if not r.text.strip():
            issues.append("empty_text")
    if probe == "B":
        if not r.tool_calls:
            issues.append("no_tool_call")
        else:
            tc = r.tool_calls[0]
            if tc.get("parse_error"):
                issues.append(f"args_json_parse_error:{tc['parse_error']}")
            if tc.get("name") != "set_color":
                issues.append(f"wrong_tool_name:{tc.get('name')!r}")
            args = tc.get("arguments")
            if not isinstance(args, dict) or "color" not in args:
                issues.append("missing_color_arg")
            elif isinstance(args.get("color"), str) and args["color"].lower() != "red":
                issues.append(f"wrong_color:{args['color']!r}")
        if r.finish_reason not in (None, "tool_calls"):
            issues.append(f"bad_finish_for_tool:{r.finish_reason}")

    if probe in ("A", "B", "C") and not r.usage.get("output_tokens"):
        issues.append("no_output_tokens")
    return issues


# ---------- per-model orchestration ----------


def bench_model(base_cfg: Config, model: str) -> dict:
    cfg = _cfg_for_model(base_cfg, model)
    report: dict[str, Any] = {"model": model, "probes": {}, "issues": {}}

    # A: streaming text
    a = _run_stream(
        cfg,
        messages=[{"role": "user", "content": "Reply with exactly: ok"}],
        system="Reply concisely.",
        tools=[],
    )
    report["probes"]["A_stream_text"] = dataclasses.asdict(a)
    report["issues"]["A_stream_text"] = classify("A", a)

    # B: streaming tool_use
    b = _run_stream(
        cfg,
        messages=[{"role": "user",
                   "content": "Call the set_color tool with color='red'. "
                              "Do not write any other text."}],
        system="You have one tool. When asked, call it.",
        tools=[SET_COLOR_TOOL],
    )
    report["probes"]["B_stream_tool"] = dataclasses.asdict(b)
    report["issues"]["B_stream_tool"] = classify("B", b)

    # C: feed back a tool result, expect the model to finish
    if b.tool_calls and not b.errors:
        tc = b.tool_calls[0]
        assistant_msg = {"role": "assistant", "content": b.text or None}
        if tc.get("id"):
            assistant_msg["tool_calls"] = [{
                "id": tc["id"],
                "type": "function",
                "function": {
                    "name": tc.get("name") or "set_color",
                    "arguments": tc.get("raw_arguments") or "{}",
                },
            }]
            c_msgs = [
                {"role": "user", "content": "Call the set_color tool with color='red'."},
                assistant_msg,
                {"role": "tool", "tool_call_id": tc["id"], "content": "ok"},
            ]
            c = _run_stream(cfg, c_msgs, "You have one tool. Reply concisely.", [SET_COLOR_TOOL])
            report["probes"]["C_tool_result"] = dataclasses.asdict(c)
            report["issues"]["C_tool_result"] = classify("C", c)
        else:
            report["probes"]["C_tool_result"] = {"skipped": "no tool_call_id in B"}
            report["issues"]["C_tool_result"] = ["skipped:no_id"]
    else:
        report["probes"]["C_tool_result"] = {"skipped": "B failed or had no tool_use"}
        report["issues"]["C_tool_result"] = ["skipped"]

    # D: non-streaming
    d = _run_call(
        cfg,
        messages=[{"role": "user", "content": "Reply with exactly: ok"}],
        system="Reply concisely.",
        tools=[],
    )
    report["probes"]["D_call"] = dataclasses.asdict(d)
    issues_d: list[str] = []
    if d.errors:
        issues_d.append("error")
    if d.finish_reason and d.finish_reason not in OPENAI_FINISH_REASONS:
        issues_d.append(f"bad_finish_reason:{d.finish_reason}")
    if not d.usage.get("output_tokens") and not d.errors:
        issues_d.append("no_output_tokens")
    report["issues"]["D_call"] = issues_d

    return report


# ---------- report ----------


def summary_line(r: dict) -> str:
    parts = []
    for probe, issues in r["issues"].items():
        if not issues:
            parts.append(f"{probe[:1]}:ok")
        else:
            tag = ",".join(i.split(":")[0] for i in issues)
            parts.append(f"{probe[:1]}:{tag}")
    return f"{r['model']:34s}  " + "  ".join(parts)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("models", nargs="*", help="Limit to these model ids (default: catalog)")
    ap.add_argument("--out", default="bench_results.json")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()

    cfg = Config.load()
    catalog = api.list_models(cfg)
    all_ids = [m["id"] for m in catalog if "id" in m]
    if args.models:
        wanted = set(args.models)
        ids = [m for m in all_ids if m in wanted]
        missing = wanted - set(all_ids)
        if missing:
            print(f"warn: not in catalog: {sorted(missing)}", file=sys.stderr)
    else:
        ids = all_ids

    print(f"benchmarking {len(ids)} models with {args.workers} workers", file=sys.stderr)
    t0 = time.monotonic()
    results: list[dict] = []
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(bench_model, cfg, m): m for m in ids}
        for fut in as_completed(futs):
            m = futs[fut]
            try:
                r = fut.result()
            except Exception as e:
                r = {"model": m, "probes": {}, "issues": {"_runner": [f"crash: {e}"]}}
            results.append(r)
            print(summary_line(r), file=sys.stderr, flush=True)

    elapsed = time.monotonic() - t0
    results.sort(key=lambda r: r["model"])
    Path(args.out).write_text(json.dumps(results, indent=2, default=str))
    print(f"\nwrote {args.out} ({elapsed:.1f}s elapsed)", file=sys.stderr)


if __name__ == "__main__":
    main()
