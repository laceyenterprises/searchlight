"""Parse and run the Grok CLI's headless Messages stream."""

from __future__ import annotations

import json
import os
import re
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
from .native import _cost, _count, _dict, _objects, _unit_credentials, _unit_limits

TOOLS = ("web_search", "web_fetch")
_TOKEN_FIELDS = ("input_tokens", "cache_read_input_tokens", "output_tokens")
_QUOTA_ERROR = re.compile(
    r"\b429\b|rate.?limit|usage limit|quota exhausted|too many requests", re.IGNORECASE
)
_SIGN_IN_PROMPT = re.compile(r"\bplease sign in\b", re.IGNORECASE)


def _total_tokens(usage):
    return sum(_count(usage.get(key)) for key in _TOKEN_FIELDS)


def _merge_turn_usage(usage, delta):
    for name, count in _dict(delta).items():
        if type(count) is int and count >= 0:
            usage[name] = count
        elif name in {"server_tool_use", "output_tokens_details"} and isinstance(
            count, dict
        ):
            tools = dict(_dict(usage.get(name)))
            tools.update(
                (tool, total)
                for tool, total in count.items()
                if type(total) is int and total >= 0
            )
            usage[name] = tools


class _MessagesProtocol(HarnessProtocol):
    harness_id = grok_harness.SPEC.id

    def __init__(self):
        self.whole_tokens = 0
        self.stream_tokens = 0
        self.turn_usage = {}

    def is_ready(self, event):
        return event.get("type") in ("message_start", "system", "assistant")

    def is_output(self, event):
        return event.get("type") in ("content_block_delta", "assistant")

    def running_usage(self, event, seen):
        match event.get("type"):
            case "assistant":
                self.whole_tokens += _total_tokens(
                    _dict(_dict(event.get("message")).get("usage"))
                )
            case "message_start":
                self.stream_tokens += _total_tokens(self.turn_usage)
                self.turn_usage = dict(_dict(_dict(event.get("message")).get("usage")))
            case "message_delta":
                _merge_turn_usage(self.turn_usage, event.get("usage"))
            case "message_stop":
                self.stream_tokens += _total_tokens(self.turn_usage)
                self.turn_usage = {}
            case "result":
                seen["tokens"] = max(
                    seen.get("tokens", 0), _total_tokens(_dict(event.get("usage")))
                )
        # A turn can be emitted in both stream and whole-message form.
        seen["tokens"] = max(
            seen.get("tokens", 0),
            self.whole_tokens,
            self.stream_tokens + _total_tokens(self.turn_usage),
        )


_TOOL_NAMES = {"websearch": "web_search", "webfetch": "web_fetch"}


def _tool_name(block):
    name = str(block.get("name", "")).casefold()
    return _TOOL_NAMES.get(name, name)


_META_TOOLS = ("search_tool",)


def _use_tool_target(block):
    """The tool a ``use_tool`` call invokes, as its normalized name, else ``use_tool``."""
    arguments = _dict(block.get("input"))
    selectors = {
        _TOOL_NAMES.get(name, name)
        for field in ("name", "tool_name", "tool")
        if isinstance((value := arguments.get(field)), str)
        and (name := value.strip().casefold())
    }
    return selectors.pop() if len(selectors) == 1 else "use_tool"


def _is_search_step(block):
    """A ``tool_use`` the CLI shows as "Web search:" (``input.variant`` WebSearch).

    The search backend reports pages it opens this way. It is a step of the web search
    tool. The backend marker and display name identify the event; its result
    identifies the action.
    """
    arguments = _dict(block.get("input"))
    variant = arguments.get("variant")
    return (
        block.get("type") == "tool_use"
        and _tool_name(block) == "web search:"
        and arguments.get("backend") is True
        and isinstance(variant, str)
        and variant.casefold() == "websearch"
    )


def _result_action(content):
    """The ``action.type`` of a search step's result, which is a JSON string."""
    if isinstance(content, list):
        content = "".join(
            item.get("text", "")
            for item in _objects(content)
            if isinstance(item.get("text"), str)
        )
    try:
        action = _dict(_dict(json.loads(content)).get("action")).get("type")
    except (TypeError, ValueError):
        return None
    return action if isinstance(action, str) else None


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
        if block.get("type") == "text"
        and isinstance(block.get("text"), str)
        and block["text"].strip()
    )


def _failed_result(event):
    return event.get("subtype") != "success" or bool(event.get("is_error"))


def _error_text(value, *, error=False):
    if isinstance(value, str) and value.strip():
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _error_text(item, error=error)
    elif isinstance(value, dict):
        for field in ("result", "errors", "error", "message"):
            yield from _error_text(value.get(field), error=field in {"error", "errors"})
        for field in ("type", "code", "status") if error else ("type", "code"):
            label = value.get(field)
            if isinstance(label, str) and label.strip():
                yield label
            elif error and field in {"code", "status"} and type(label) is int:
                yield str(label)


def _diagnostics(events, stderr):
    for event in events:
        kind = event.get("type")
        if kind == "error" or (kind == "result" and _failed_result(event)):
            yield from _error_text(event, error=kind == "error")
        elif kind == "sew.raw_stdout":
            yield from _error_text(event.get("text"))
    if stderr.strip():
        yield stderr


def _receipt(events):
    """Read a Grok CLI run: whole ``assistant`` messages, else Anthropic stream events.

    ``streaming-messages-json`` emits one ``assistant`` event per turn and a closing
    ``result``. A stream that carries both forms (``--include-partial-messages``) is
    read from the whole messages only, so no turn, token or tool call counts twice.
    """
    whole = any(event.get("type") == "assistant" for event in events)
    answer, model, stop_reason = "", None, None
    usage, server_tools = Counter(), Counter()
    calls, blocks, turn_usage, partial_inputs = {}, {}, {}, {}
    steps, step_results, meta_calls = set(), {}, {}
    foreign_calls = set()
    result_usage = {}
    requests = []
    incomplete_stream = False
    turns, reported_turns = 0, None
    failed, result_text = False, ""

    def tally_usage(message_usage):
        for name, count in message_usage.items():
            if name.endswith("_tokens"):
                usage[name] += _count(count)
        for name, count in _dict(message_usage.get("server_tool_use")).items():
            server_tools[name] += _count(count)

    def record_request(message_usage):
        tally_usage(message_usage)
        requests.append(grok_harness.request_usage(message_usage))

    def end_turn(turn_blocks, stop):
        nonlocal answer
        for index, block in turn_blocks.items():
            if block.get("type") in ("tool_use", "server_tool_use"):
                call_id = block.get("id")
                key = (
                    call_id if isinstance(call_id, str) and call_id else (turns, index)
                )
                name = _tool_name(block)
                if name in _META_TOOLS:
                    meta_calls[key] = name
                elif _is_search_step(block):
                    steps.add(key)
                else:
                    target = _use_tool_target(block) if name == "use_tool" else name
                    if target in TOOLS:
                        calls[key] = target
                    else:
                        # Keep foreign observations even if this ID also names a web call.
                        foreign_calls.add((key, target))
        if stop != "tool_use":
            answer = _answer_text(block for _, block in sorted(turn_blocks.items()))

    for event in events:
        kind = event.get("type")
        if kind == "result":
            failed = failed or _failed_result(event)
            result_usage = _dict(event.get("usage")) or result_usage
            if type(event.get("num_turns")) is int and event["num_turns"] >= 0:
                reported_turns = event["num_turns"]
            stop_reason = event.get("stop_reason") or stop_reason
            if isinstance(event.get("result"), str):
                result_text = event["result"]
        elif kind == "user":
            for block in _objects(_dict(event.get("message")).get("content")):
                call_id = block.get("tool_use_id")
                if (
                    block.get("type") == "tool_result"
                    and isinstance(call_id, str)
                    and call_id
                ):
                    step_results[call_id] = block.get("content")
        elif whole:
            if kind != "assistant":
                continue
            message = _dict(event.get("message"))
            turns += 1
            model = message.get("model") or model
            stop_reason = message.get("stop_reason")
            record_request(_dict(message.get("usage")))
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
                    incomplete_stream |= bool(turn_usage)
                    tally_usage(turn_usage)
                    message = _dict(event.get("message"))
                    model = message.get("model") or model
                    blocks = {
                        index: dict(block)
                        for index, block in enumerate(_objects(message.get("content")))
                    }
                    partial_inputs = {}
                    turn_usage = dict(_dict(message.get("usage")))
                    stop_reason = message.get("stop_reason")
                case "content_block_start":
                    blocks[event.get("index", 0)] = dict(
                        _dict(event.get("content_block"))
                    )
                case "content_block_delta":
                    index = event.get("index", 0)
                    block = blocks.get(index)
                    delta = _dict(event.get("delta"))
                    if block is not None and delta.get("type") == "text_delta":
                        text = block.get("text")
                        fragment = delta.get("text")
                        if isinstance(fragment, str):
                            block["text"] = (
                                text if isinstance(text, str) else ""
                            ) + fragment
                    elif block is not None and delta.get("type") == "citations_delta":
                        if url := _dict(delta.get("citation")).get("url"):
                            block.setdefault("citation_urls", []).append(url)
                    elif block is not None and delta.get("type") == "input_json_delta":
                        if isinstance((fragment := delta.get("partial_json")), str):
                            partial_inputs.setdefault(index, []).append(fragment)
                case "message_delta":
                    _merge_turn_usage(turn_usage, event.get("usage"))
                    stop_reason = (
                        _dict(event.get("delta")).get("stop_reason") or stop_reason
                    )
                case "message_stop":
                    turns += 1
                    record_request(turn_usage)
                    for index, fragments in partial_inputs.items():
                        block = blocks.get(index)
                        if block is None:
                            continue
                        try:
                            block["input"] = json.loads("".join(fragments))
                        except ValueError:
                            block["input"] = None
                    end_turn(blocks, stop_reason)
                    blocks, partial_inputs, turn_usage = {}, {}, {}
    tally_usage(turn_usage)
    if not answer and not failed and result_text.strip():
        answer = result_text
    observed_turns = turns if reported_turns is None else reported_turns
    complete_requests = (
        requests
        and len(requests) == observed_turns
        and None not in requests
        and not incomplete_stream
        and not turn_usage
        and any(usage.values())
        and all(
            usage[key] == result_usage[key]
            for key in (*_TOKEN_FIELDS, "cache_creation_input_tokens")
            if type(result_usage.get(key)) is int
        )
    )
    if not any(usage.values()):
        for name, count in result_usage.items():
            if name.endswith("_tokens"):
                usage[name] = _count(count)
    for name, count in _dict(result_usage.get("server_tool_use")).items():
        server_tools[name] = max(server_tools[name], _count(count))
    for key in steps:
        name = (
            "web_fetch"
            if _result_action(step_results.get(key)) == "open_page"
            else "web_search"
        )
        calls[key] = name
    counts = Counter(calls.values())
    counts.update(name for _, name in foreign_calls)
    meta = Counter(meta_calls.values())
    observed = {
        "searches": max(counts["web_search"], server_tools["web_search_requests"]),
        "fetches": max(counts["web_fetch"], server_tools["web_fetch_requests"]),
        "turns": turns if reported_turns is None else reported_turns,
    }
    return (
        answer,
        model,
        dict(usage),
        observed,
        counts,
        stop_reason,
        failed,
        meta,
        requests if complete_requests else None,
    )


def _check_unit_outcome(outcome, events, model_id, *, diagnostics, worked):
    from ..judge_transport import _WORK_UNIT_QUOTA
    from ..kernel.runner import RunnerStop, model_matches_pin
    from ..live_harness import AUTH_ERROR_RE

    if outcome.cancelled:
        raise RunnerStop("cancelled")
    if outcome.budget_killed:
        raise RunnerStop("failed", "max_tokens_exhausted")
    for event in events:
        if event.get("type") in {"assistant", "message_start"}:
            served = _dict(event.get("message")).get("model")
            if (
                isinstance(served, str)
                and served.strip()
                and not model_matches_pin(model_id, served)
            ):
                raise RunnerStop("failed", "model_pin_mismatch")
    if not worked:
        if AUTH_ERROR_RE.search(diagnostics) or _SIGN_IN_PROMPT.search(diagnostics):
            raise RunnerStop("held", "sign_in_required")
        if _QUOTA_ERROR.search(diagnostics) or _WORK_UNIT_QUOTA.search(diagnostics):
            raise RunnerStop("held", "provider_quota_exhausted")


def grok_cell(profile, record, *, prompt, clock, unit_budget=None, cancelled=None):
    from ..live_harness import spawn_and_capture
    from .run import _answer_status, now

    if unit_budget is None:
        login_home = os.environ.get("GROK_HOME")
    else:
        _, auth_env, _ = _unit_credentials(profile.harness, "account")
        login_home = auth_env["GROK_HOME"]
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
        if unit_budget is None:
            load_gate.wait()  # With --max-load, start only when the host is quiet.
        limits = resolve_live_limits(config)
        if unit_budget is not None:
            limits = _unit_limits(limits, unit_budget)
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
            limits=limits,
            protocol=_MessagesProtocol(),
            **({"cancel_event": cancelled} if unit_budget is not None else {}),
        )
    events = [entry["event"] for entry in outcome.events]
    answer, model, usage, counts, tools, stop_reason, result_failed, meta, requests = (
        _receipt(events)
    )
    foreign = sorted(tools.keys() - set(TOOLS))
    status = _answer_status(answer)
    error = None if status == "ok" else status
    if outcome.spawn_error is not None:
        status, error = "unavailable", "harness_spawn_error"
    elif outcome.timed_out or outcome.boot_timed_out:
        status, error = "timeout", "harness_timeout"
    elif outcome.capture_overflow or foreign:
        status, error = "failed", "harness_capture_or_isolation"
    elif (
        outcome.exit_code != 0
        or result_failed
        or any(event.get("type") == "error" for event in events)
    ):
        status, error = "failed", "harness_failed"
    diagnostics = ""
    if error == "harness_failed" or outcome.boot_timed_out:
        diagnostics = "\n".join(_diagnostics(events, outcome.stderr_tail))
    if unit_budget is not None:
        # A hold can replay the prompt. Keep the failed cell if work already ran.
        _check_unit_outcome(
            outcome,
            events,
            model_id,
            diagnostics=diagnostics,
            worked=bool(
                answer or tools or _total_tokens(usage) or outcome.running_tokens
            ),
        )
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
        "cost": _cost(
            0.0, "none" if outcome.spawn_error is not None else "subscription"
        ),
        "latency_ms": round((clock() - started) * 1000, 1),
        "ended_at": now(),
    }
    if requests is not None:
        result["request_usage"] = requests
    if meta:
        result["harness_meta_calls"] = dict(meta)
    if error == "harness_capture_or_isolation" and foreign:
        result["foreign_tools"] = foreign
    if diagnostics:
        result["detail"] = scrub_value(diagnostics)[:500]
    result["cited_urls"] = [source["url"] for source in render(result).sources]
    return scrub_value(result)
