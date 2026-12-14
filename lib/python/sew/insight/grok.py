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
        return event.get("type") in ("message_start", "system", "assistant")

    def is_output(self, event):
        return event.get("type") in ("content_block_delta", "assistant")


_TOOL_NAMES = {"websearch": "web_search", "webfetch": "web_fetch"}


def _tool_name(block):
    name = str(block.get("name", "")).casefold()
    return _TOOL_NAMES.get(name, name)


def _answer_text(blocks):
    """Join the text blocks of one message, each followed by its citation links."""
    return "".join(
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
        for block in blocks
        if block.get("type") == "text" and str(block.get("text", "")).strip()
    )


def _receipt(events):
    """Read a Grok CLI run: whole ``assistant`` messages, else Anthropic stream events.

    ``streaming-messages-json`` emits one ``assistant`` event per turn and a closing
    ``result``. A stream that carries both forms (``--include-partial-messages``) is
    read from the whole messages only, so no turn, token or tool call counts twice.
    """
    whole = any(event.get("type") == "assistant" for event in events)
    answer, model, stop_reason = "", None, None
    usage, server_tools = Counter(), Counter()
    calls, blocks, turn_usage = {}, {}, {}
    turns = 0
    failed, result_text = False, ""

    def end_turn(turn_blocks, stop):
        nonlocal answer
        for index, block in turn_blocks.items():
            if block.get("type") in ("tool_use", "server_tool_use"):
                calls[block.get("id") or (turns, index)] = _tool_name(block)
        if stop != "tool_use":
            answer = _answer_text(block for _, block in sorted(turn_blocks.items()))

    for event in events:
        kind = event.get("type")
        if kind == "result":
            failed = failed or event.get("subtype") != "success" or bool(
                event.get("is_error")
            )
            result_usage = _dict(event.get("usage"))
            if not usage:
                for name, count in result_usage.items():
                    if name.endswith("_tokens"):
                        usage[name] += _count(count)
            for name, count in _dict(result_usage.get("server_tool_use")).items():
                server_tools[name] = max(server_tools[name], _count(count))
            turns = max(turns, _count(event.get("num_turns")))
            stop_reason = event.get("stop_reason") or stop_reason
            if isinstance(event.get("result"), str):
                result_text = event["result"]
        elif whole:
            if kind != "assistant":
                continue
            message = _dict(event.get("message"))
            turns += 1
            model = message.get("model") or model
            stop_reason = message.get("stop_reason")
            for name, count in _dict(message.get("usage")).items():
                if name.endswith("_tokens"):
                    usage[name] += _count(count)
            end_turn(
                {
                    index: dict(block)
                    for index, block in enumerate(_objects(message.get("content")))
                },
                stop_reason,
            )
        else:
            match kind:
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
                    blocks[event.get("index", 0)] = dict(
                        _dict(event.get("content_block"))
                    )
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
                    end_turn(blocks, stop_reason)
                    blocks, turn_usage = {}, {}
    if not answer and result_text.strip():
        answer = result_text
    counts = Counter(calls.values())
    observed = {
        "searches": max(counts["web_search"], server_tools["web_search_requests"]),
        "fetches": max(counts["web_fetch"], server_tools["web_fetch_requests"]),
        "turns": turns,
    }
    return answer, model, dict(usage), observed, counts, stop_reason, failed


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
    answer, model, usage, counts, tools, stop_reason, result_failed = _receipt(events)
    status = _answer_status(answer)
    error = None if status == "ok" else status
    if outcome.spawn_error is not None:
        status, error = "unavailable", "harness_spawn_error"
    elif outcome.timed_out or outcome.boot_timed_out:
        status, error = "timeout", "harness_timeout"
    elif outcome.capture_overflow or tools.keys() - set(TOOLS):
        status, error = "failed", "harness_capture_or_isolation"
    elif (
        outcome.exit_code != 0
        or result_failed
        or any(event.get("type") == "error" for event in events)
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
