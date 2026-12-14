"""Parse and run the Grok CLI's headless Messages stream."""

from __future__ import annotations

import os
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from .. import load_gate
from ..harness import HarnessRunConfig
from ..harnesses import grok as grok_harness
from ..live_harness import (
    HarnessProtocol,
    child_environment,
    resolve_live_limits,
    scrub_value,
)
from .answers import render
from .native import _cost, _count, _dict, _objects

TOOLS = ("web_search", "web_fetch")


class _MessagesProtocol(HarnessProtocol):
    harness_id = grok_harness.SPEC.id

    def is_ready(self, event):
        return event.get("type") == "message_start"

    def is_output(self, event):
        return event.get("type") == "content_block_delta"


def _receipt(events):
    answer, model, stop_reason = "", None, None
    usage, server_tools = Counter(), Counter()
    calls, blocks, turn_usage = {}, {}, {}
    turns = 0
    for event in events:
        match event.get("type"):
            case "message_start":
                message = _dict(event.get("message"))
                model = message.get("model") or model
                blocks = {
                    index: dict(block)
                    for index, block in enumerate(_objects(message.get("content")))
                }
                turn_usage = dict(_dict(message.get("usage")))
                stop_reason = message.get("stop_reason")
            case "content_block_start":
                blocks[event.get("index", 0)] = dict(_dict(event.get("content_block")))
            case "content_block_delta":
                block = blocks.get(event.get("index", 0))
                delta = _dict(event.get("delta"))
                if block is not None and delta.get("type") == "text_delta":
                    block["text"] = block.get("text", "") + delta.get("text", "")
                elif block is not None and delta.get("type") == "citations_delta":
                    if url := _dict(delta.get("citation")).get("url"):
                        block.setdefault("citation_urls", []).append(url)
            case "message_delta":
                turn_usage.update(_dict(event.get("usage")))
                stop_reason = (
                    _dict(event.get("delta")).get("stop_reason") or stop_reason
                )
            case "message_stop":
                turns += 1
                for name, count in turn_usage.items():
                    if name.endswith("_tokens"):
                        usage[name] += _count(count)
                for name, count in _dict(turn_usage.get("server_tool_use")).items():
                    server_tools[name] += _count(count)
                for index, block in blocks.items():
                    if block.get("type") in ("tool_use", "server_tool_use"):
                        name = str(block.get("name", "")).casefold()
                        calls[block.get("id") or (turns, index)] = {
                            "websearch": "web_search",
                            "webfetch": "web_fetch",
                        }.get(name, name)
                if stop_reason != "tool_use":
                    answer = "".join(
                        block.get("text", "")
                        + "".join(
                            f" [source]({url})"
                            for url in [
                                *block.get("citation_urls", []),
                                *(
                                    item["url"]
                                    for item in _objects(block.get("citations"))
                                    if item.get("url")
                                ),
                            ]
                        )
                        for _, block in sorted(blocks.items())
                        if block.get("type") == "text"
                        and str(block.get("text", "")).strip()
                    )
                blocks, turn_usage = {}, {}
    counts = Counter(calls.values())
    observed = {
        "searches": max(counts["web_search"], server_tools["web_search_requests"]),
        "fetches": max(counts["web_fetch"], server_tools["web_fetch_requests"]),
        "turns": turns,
    }
    return answer, model, dict(usage), observed, counts, stop_reason


def grok_cell(profile, record, *, prompt, clock):
    from ..live_harness import spawn_and_capture
    from .run import _answer_status, now

    login_home = os.environ.get("GROK_HOME")
    if not login_home or not Path(login_home).is_absolute():
        return {**record, "status": "unavailable", "error_class": "missing_grok_home"}
    model_id = record["request"]["body"]["model"]
    config = HarnessRunConfig(
        harness_id=grok_harness.SPEC.id,
        provider_id="native",
        task_id=record["question_id"],
        mode="live",
        model_id=model_id,
        timeout_seconds=profile.timeout_seconds,
        boot_timeout_seconds=profile.timeout_seconds,
    )
    started = clock()
    with TemporaryDirectory(prefix="sew-insight-grok-") as directory:
        scratch = Path(directory)
        prompt_file = scratch / "prompt.txt"
        prompt_file.write_text(prompt, encoding="utf-8")
        env = child_environment(config, os.environ)
        for name in list(env):
            if name.startswith(("ANTHROPIC_", "OPENAI_")) or name in (
                "CLAUDE_CONFIG_DIR",
                "CODEX_HOME",
            ):
                del env[name]
        env.update(HOME=directory, TMPDIR=directory, GROK_HOME=login_home)
        load_gate.wait()  # With --max-load, start only when the host is quiet.
        outcome = spawn_and_capture(
            [
                "grok",
                "--prompt-file",
                str(prompt_file),
                "--cwd",
                directory,
                "--model",
                model_id,
                "--output-format",
                "streaming-messages-json",
                "--always-approve",
                "--no-auto-update",
                "--no-subagents",
                "--no-memory",
                "--max-turns",
                str(record["budget"]["max_turns"]),
                "--tools",
                ",".join(TOOLS),
            ],
            prompt="",
            cwd=scratch,
            env=env,
            limits=resolve_live_limits(config),
            protocol=_MessagesProtocol(),
        )
    events = [entry["event"] for entry in outcome.events]
    answer, model, usage, counts, tools, stop_reason = _receipt(events)
    status = _answer_status(answer)
    error = None if status == "ok" else status
    if outcome.spawn_error is not None:
        status, error = "unavailable", "harness_spawn_error"
    elif outcome.timed_out or outcome.boot_timed_out:
        status, error = "timeout", "harness_timeout"
    elif outcome.capture_overflow or tools.keys() - set(TOOLS):
        status, error = "failed", "harness_capture_or_isolation"
    elif outcome.exit_code != 0 or any(
        event.get("type") == "error" for event in events
    ):
        status, error = "failed", "harness_failed"
    result = {
        **record,
        "status": status,
        "error_class": error,
        "kind": profile.kind,
        "model": model,
        "reported_models": [model] if model else [],
        "response": answer,
        "items": [],
        "usage": usage,
        "tool_counts": counts,
        "tools_enabled": list(TOOLS),
        "subagents_enabled": False,
        "stop_reason": stop_reason,
        "cost": _cost(0.0, "none" if outcome.spawn_error is not None else "subscription"),
        "latency_ms": round((clock() - started) * 1000, 1),
        "ended_at": now(),
    }
    result["cited_urls"] = [source["url"] for source in render(result).sources]
    return scrub_value(result)
