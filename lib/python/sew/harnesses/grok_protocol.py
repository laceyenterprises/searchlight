"""Grok Build CLI 1.0.70 ``--output-format streaming-messages-json`` protocol.

The stream opens with a ``system``/``init`` event that names the offered tools
and the auth source, carries one whole ``assistant`` message per turn, and
closes with a ``result``. The prompt goes in a file (``--prompt-file``): the
CLI's headless mode does not read stdin.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from ..live_harness import HarnessProtocol, HarnessSummary
from .grok import NATIVE_TOOLS, usage_row

PROMPT_FILE = "grok-prompt.txt"
_TOKEN_FIELDS = (
    "input_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "output_tokens",
)


def _total(usage: object) -> int:
    if not isinstance(usage, Mapping):
        return 0
    return sum(
        value
        for key in _TOKEN_FIELDS
        if type(value := usage.get(key)) is int and value >= 0
    )


def _blocks(message: Mapping) -> list:
    content = message.get("content")
    return [block for block in content if isinstance(block, Mapping)] if isinstance(content, list) else []


def init_refusal(event: Mapping) -> str | None:
    """Why an init event's tool surface or auth source is outside the native arm."""
    tools = event.get("tools")
    if not isinstance(tools, list) or not all(isinstance(tool, str) for tool in tools):
        return "Grok init event did not list its tools"
    foreign = sorted(set(tools) - NATIVE_TOOLS)
    if foreign:
        return "Grok offered tools outside the native arm: " + ", ".join(foreign)
    if event.get("apiKeySource") != "oauth":
        return "Grok init event did not report the account login (apiKeySource oauth)"
    return None


class GrokProtocol(HarnessProtocol):
    harness_id = "grok"
    takes_prompt_in_argv = True

    def argv(self, binary, config, last_message_path):
        scratch = Path(last_message_path).parent
        argv = [
            binary,
            "--prompt-file",
            str(scratch / PROMPT_FILE),
            "--cwd",
            str(scratch),
            "--output-format",
            "streaming-messages-json",
        ]
        if config.model_id:
            argv += ["--model", config.model_id]
        return argv + list(config.harness_args)

    def prompt_argv(self, binary, config, last_message_path, prompt):
        path = Path(last_message_path).parent / PROMPT_FILE
        path.write_text(prompt or "", encoding="utf-8")
        path.chmod(0o600)
        return self.argv(binary, config, last_message_path)

    def is_ready(self, event):
        return event.get("type") == "system" and event.get("subtype") == "init"

    def is_output(self, event):
        return event.get("type") in {"assistant", "result"}

    def running_usage(self, event, seen):
        if event.get("type") != "assistant":
            return
        message = event.get("message")
        if not isinstance(message, Mapping):
            return
        key = message.get("id")
        usage_key = f"id:{key}" if isinstance(key, str) and key else f"anon:{len(seen)}"
        seen[usage_key] = _total(message.get("usage"))

    def summarize(self, events, last_message):
        inits = [event for event in events if self.is_ready(event)]
        result = next((e for e in reversed(events) if e.get("type") == "result"), None)
        usage = usage_row(result.get("usage")) if result is not None else None
        for init in inits:
            refusal = init_refusal(init)
            if refusal is not None:
                return HarnessSummary(None, usage, (refusal,), True, False)
        if result is None:
            return HarnessSummary(None, None, (), False, False)
        if not inits:
            return HarnessSummary(
                None, usage, ("Grok stream did not emit a system/init event",), True, False
            )
        subtype = result.get("subtype")
        is_error = bool(result.get("is_error")) or subtype != "success"
        text = result.get("result") if isinstance(result.get("result"), str) else None
        if not is_error and not (text or "").strip():
            # The result string is optional; the whole-message adapter reads the
            # answer from the last assistant message that has one.
            from ..insight.grok import _answer_text

            text = next(
                (
                    answer
                    for event in reversed(events)
                    if event.get("type") == "assistant"
                    and isinstance(event.get("message"), Mapping)
                    and (answer := _answer_text(_blocks(event["message"])))
                ),
                text,
            )
        errors: list[str] = []
        if is_error:
            reported = result.get("errors")
            if isinstance(reported, list):
                errors.extend(str(item) for item in reported if item)
            errors.append(str(text or subtype or "error"))
        return HarnessSummary(
            final_text=None if is_error else text,
            usage=usage,
            error_messages=tuple(errors),
            reported_error=is_error,
            harness_budget_hit=subtype == "error_max_turns",
        )
