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


def _counters(record):
    """The ``usage.server_tool_use`` search and fetch counts a message or result reports."""
    usage = record.get("usage")
    server = usage.get("server_tool_use") if isinstance(usage, Mapping) else None
    for counter, group in (("web_search_requests", "search"), ("web_fetch_requests", "fetch")):
        value = server.get(counter) if isinstance(server, Mapping) else None
        if type(value) is int and value > 0:
            yield group, value


class ProviderCallMeter:
    """Grok's provider calls, counted as the Grok Insight adapter counts them.

    Grok runs web search on its backend. Each search or fetch is a call with an
    id: a ``server_tool_use`` or ``tool_use`` block named for the tool, or a
    backend ``Web search:`` step, which is a fetch when its result reports
    ``open_page`` and a search otherwise. ``usage.server_tool_use`` counters
    cover calls no event showed: each assistant turn's (by message id) add up,
    and the closing result's is a floor on that sum. Searches and fetches each
    count as the largest of their ids, their turn sum and their closing counter;
    any other search-reaching call (an ``X search:``) adds one per id. Totals are
    kept as observations arrive, so each costs the same however long the stream is.

    While the stream runs, a step whose result has not arrived may yet be a fetch a
    counter already covers, so ``observe`` returns a lower bound: pending steps
    count only beyond the counters' slack. ``settle`` returns the final count,
    in which a step that never got a result is a search.
    """

    def __init__(self):
        self._kinds = {}  # call id -> "search", "fetch" or "call"
        self._steps, self._opened, self._resolved = set(), set(), set()
        self._pending = set()  # steps filed as searches whose result has not arrived
        self._counts = {"search": 0, "fetch": 0, "call": 0}
        self._reported = {"search": 0, "fetch": 0}
        self._turns = {"search": {}, "fetch": {}}  # turn -> its latest counter
        self._turn_sums = {"search": 0, "fetch": 0}

    def _assign(self, call_id, kind):
        if kind != "search":
            self._pending.discard(call_id)
        previous = self._kinds.get(call_id)
        if previous != kind:
            if previous is not None:
                self._counts[previous] -= 1
            self._kinds[call_id] = kind
            self._counts[kind] += 1

    def observe(self, observations):
        """Take one event's observations; return the lower bound on the run's calls so far."""
        for kind, value in observations:
            if kind in ("reported-search", "reported-fetch"):
                group = kind.removeprefix("reported-")
                self._reported[group] = max(self._reported[group], value)
            elif kind in ("turn-search", "turn-fetch"):
                group, (turn, count) = kind.removeprefix("turn-"), value
                self._turn_sums[group] += count - self._turns[group].get(turn, 0)
                self._turns[group][turn] = count
            elif kind == "step":
                self._steps.add(value)
                self._assign(value, "fetch" if value in self._opened else "search")
                if value not in self._opened and value not in self._resolved:
                    self._pending.add(value)
            elif kind == "opened":
                self._opened.add(value)
                self._pending.discard(value)
                if value in self._steps:
                    self._assign(value, "fetch")
            elif kind == "resolved":
                self._resolved.add(value)
                self._pending.discard(value)
            else:
                self._assign(value, kind)
        return self.lower_bound

    def _counter(self, group):
        return max(self._turn_sums[group], self._reported[group])

    @property
    def lower_bound(self):
        """The fewest calls the observations so far allow: a pending step may be a call a counter covers."""
        pending = len(self._pending)
        searches = self._counts["search"] - pending  # each pending step is filed as a search
        slack = max(0, self._counter("search") - searches) + max(0, self._counter("fetch") - self._counts["fetch"])
        return (
            max(searches, self._counter("search"))
            + max(self._counts["fetch"], self._counter("fetch"))
            + max(0, pending - slack)
            + self._counts["call"]
        )

    @property
    def total(self):
        """The final count: a step without a result is a search."""
        return sum(max(self._counts[group], self._counter(group)) for group in ("search", "fetch")) + self._counts["call"]

    def settle(self):
        """The stream has ended: return the final count."""
        return self.total


def _final_answer_turn(events) -> tuple[Mapping, str] | None:
    """The last answer-bearing assistant turn and its rendered text, citations included."""
    from ..insight.grok import _answer_text

    for event in reversed(events):
        message = event.get("message") if event.get("type") == "assistant" else None
        if isinstance(message, Mapping) and message.get("stop_reason") != "tool_use":
            if answer := _answer_text(_blocks(message)):
                return message, answer
    return None


def init_refusal(event: Mapping) -> str | None:
    """Why an init event's tool surface or auth source is outside the native arm."""
    tools = event.get("tools")
    if not isinstance(tools, list) or not all(isinstance(tool, str) for tool in tools):
        return "Grok init event did not list its tools"
    foreign = sorted(set(tools) - NATIVE_TOOLS)
    if foreign:
        return "Grok offered tools outside the native arm: " + ", ".join(foreign)
    missing = sorted(NATIVE_TOOLS - set(tools))
    if missing:
        return "Grok init event did not offer the native tools: " + ", ".join(missing)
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

    def provider_call_meter(self):
        """A fresh meter for one run; live_harness feeds it :meth:`provider_calls_in`."""
        return ProviderCallMeter()

    def provider_calls_in(self, contract, event, ordinal=0):
        """What one event tells the meter: calls by id, page reads, closing counters."""
        from ..arms import provider_tool_calls
        from ..insight.grok import _META_TOOLS, _is_search_step, _result_action, _tool_name, _use_tool_target

        observations = []
        kind, message = event.get("type"), event.get("message")
        if kind == "user" and isinstance(message, Mapping):
            for block in _blocks(message):
                call_id = block.get("tool_use_id")
                if block.get("type") == "tool_result" and isinstance(call_id, str) and call_id:
                    opened = _result_action(block.get("content")) == "open_page"
                    observations.append(("opened" if opened else "resolved", call_id))
        elif kind == "assistant" and isinstance(message, Mapping):
            for index, block in enumerate(_blocks(message)):
                if block.get("type") not in ("tool_use", "server_tool_use"):
                    continue
                call_id = block.get("id")
                if not isinstance(call_id, str) or not call_id:
                    call_id = f"event-{ordinal}-{index}"
                name = _tool_name(block)
                target = _use_tool_target(block) if name == "use_tool" else name
                if _is_search_step(block):
                    observations.append(("step", call_id))
                elif target == "web_search":
                    observations.append(("search", call_id))
                elif target == "web_fetch":
                    observations.append(("fetch", call_id))
                elif name not in _META_TOOLS and provider_tool_calls(contract, [{**block, "type": "tool_use"}]):
                    observations.append(("call", call_id))
            turn = message.get("id")
            if not isinstance(turn, str) or not turn:
                turn = f"event-{ordinal}"
            observations += [(f"turn-{group}", (turn, count)) for group, count in _counters(message)]
        elif kind == "result":
            observations += [(f"reported-{group}", count) for group, count in _counters(event)]
        return observations

    def served_model_refusal(self, events, model_id):
        """Why the answer is not verified as ``model_id``'s: a turn reports another
        served model, or the answer turn has no served-model metadata.

        Uses the alias-aware pin check of the Grok Insight adapter. The init event's
        model is the configured one, not the served one, so it does not count.
        """
        from ..kernel.runner import model_matches_pin

        answer = _final_answer_turn(events)
        answer_message = answer[0] if answer is not None else None
        answer_id = answer_message.get("id") if answer_message is not None else None
        verified = False
        for event in events:
            message = event.get("message") if event.get("type") in ("assistant", "message_start") else None
            served = message.get("model") if isinstance(message, Mapping) else None
            if isinstance(served, str) and served.strip():
                if not model_matches_pin(model_id, served):
                    return f"Grok served {served.strip()[:128]}, not the requested {model_id}"
                if message is answer_message or (
                    event.get("type") == "message_start"
                    and isinstance(answer_id, str)
                    and answer_id
                    and message.get("id") == answer_id
                ):
                    verified = True
        if not verified:
            return f"Grok reported no served model for the answer turn, so the answer is not verified as {model_id}"
        return None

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
        if not is_error and (answer := _final_answer_turn(events)):
            # The closing assistant turn is the deliverable, citations included, as
            # in the whole-message adapter. The result string is the fallback.
            text = answer[1]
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
