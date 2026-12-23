"""Per-question native harnesses and vendor-specific response metadata."""

from __future__ import annotations

import json
import math
import os
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import replace
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from .. import broker_auth, load_gate
from ..arms import audit_transcript, prepare_arm_spawn, provider_tool_calls
from ..cost_model import load_price_table, model_cost
from ..harnesses import codex as codex_harness
from ..harnesses import grok as grok_harness
from ..providers import classify_http_status
from .catalog import InsightError
from .cost import usage_evidence


def resolve_gemini_project(profile):
    """Expand the Cloud resource name only when a permitted cell is sent."""
    project = os.environ.get("GOOGLE_CLOUD_PROJECT", "")
    if not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]|[0-9]{6,20}", project):
        raise InsightError("Gemini platform requires GOOGLE_CLOUD_PROJECT")
    poll = (
        {
            **profile.poll,
            "status_url": profile.poll["status_url"].replace("{project}", project),
        }
        if profile.poll
        else None
    )
    return replace(
        profile, endpoint=profile.endpoint.replace("{project}", project), poll=poll
    )


def _dict(value):
    return value if isinstance(value, Mapping) else {}


def _objects(value):
    return (
        (item for item in value if isinstance(item, Mapping))
        if isinstance(value, list)
        else ()
    )


def _count(value):
    return value if type(value) is int and value >= 0 else 0


def _cost(usd, basis, **evidence):
    return {"usd": usd, "basis": basis, "credits": 0.0, **evidence}


def _list_model_cost(model, usage, table, *, on_date=None):
    if not isinstance(model, str) or not usage:
        return model_cost(
            model if isinstance(model, str) else None, None, table, on_date=on_date
        )
    # Harness meters separate reasoning from output. The tariff prices both.
    priced_usage = {
        **usage,
        "accounting_source": "measured",
        "output": usage["output"] + (usage.get("reasoning") or 0),
    }
    return model_cost(model, priced_usage, table, on_date=on_date)


def _scrub(value, secret):
    return (
        json.loads(
            json.dumps(value, default=str).replace(
                json.dumps(secret)[1:-1], "<redacted:credential>"
            )
        )
        if secret
        else value
    )


def _add_usage(total, usage):
    for name, value in _dict(usage).items():
        if isinstance(value, Mapping):
            _add_usage(total.setdefault(name, {}), value)
        elif type(value) is int:
            total[name] = total.get(name, 0) + value


def _claude_messages_response(raw):
    """Fold Anthropic's SSE deltas into the raw Messages API object."""
    if isinstance(raw, Mapping):
        return raw
    message, blocks, tool_inputs = {}, {}, {}
    for line in (raw or "").splitlines():
        if not line.startswith("data:"):
            continue
        event = json.loads(line.removeprefix("data:"))
        match event.get("type"):
            case "message_start":
                message = event["message"]
            case "content_block_start":
                blocks[event["index"]] = event["content_block"]
            case "content_block_delta":
                index, delta = event["index"], event["delta"]
                block = blocks[index]
                if delta["type"] == "input_json_delta":
                    tool_inputs[index] = (
                        tool_inputs.get(index, "") + delta["partial_json"]
                    )
                elif delta["type"] == "citations_delta":
                    if block.get("citations") is None:
                        block["citations"] = []
                    block["citations"].append(delta["citation"])
                else:
                    field = delta["type"].removesuffix("_delta")
                    block[field] = (block.get(field) or "") + delta[field]
            case "message_delta":
                message.update(event["delta"])
                usage = message.setdefault("usage", {})
                for field, value in _dict(event.get("usage")).items():
                    if isinstance(value, Mapping):
                        usage.setdefault(field, {}).update(value)
                    else:
                        usage[field] = value
            case "error":
                return {"error": event["error"]}
            case "message_stop":
                for index, data in tool_inputs.items():
                    blocks[index]["input"] = json.loads(data)
                return {
                    **message,
                    "content": [blocks[index] for index in sorted(blocks)],
                }
    raise ValueError("Messages stream ended before message_stop")


def anthropic_cell(profile, record, *, transport, headers, secret, sleep, clock):
    from .run import now, send_http_request
    from ..live_harness import _claude_usage_row

    body = record["request"]["body"]
    messages = list(body["messages"])
    started = clock()
    turns, usage, response = [], {}, None
    status, error, resumes = "failed", "pause_turn_limit", 0
    cost = _cost(0.0, "none")
    for attempt in range(profile.max_resumes + 1):
        remaining = profile.timeout_seconds - (clock() - started)
        if remaining <= 0:
            status, error = "timeout", "messages_timeout"
            break
        response, error = send_http_request(
            transport,
            profile.method,
            profile.endpoint,
            headers,
            {**body, "messages": messages},
            timeout=remaining,
            sleep=sleep,
            retries=0,
        )
        resumes = attempt
        if response is None:
            status = error
            if error != "blocked_term":
                cost = _cost(profile.est_cost_usd, "estimate")
            break
        status = classify_http_status(response.status_code)
        if status != "ok":
            error = f"http_{response.status_code}"
            if response.status_code >= 500:
                cost = _cost(profile.est_cost_usd, "estimate")
            break
        try:
            message = _claude_messages_response(response.body)
        except (AttributeError, KeyError, TypeError, ValueError):
            message = {"partial_stream": response.body}
        turns.append(message)
        _add_usage(usage, message.get("usage"))
        reason = message.get("stop_reason")
        returned_model = message.get("model")
        if returned_model and returned_model != body["model"]:
            status, error = "failed", "unexpected_model"
            break
        if reason == "end_turn":
            status, error = "ok", None
            break
        if reason != "pause_turn" or not isinstance(message.get("content"), list):
            status, error = "failed", f"messages_{reason or 'incomplete'}"
            break
        status, error = "failed", "pause_turn_limit"
        messages = [*messages, {"role": "assistant", "content": message["content"]}]

    server = _dict(usage.get("server_tool_use"))
    counts = {
        "searches": server.get("web_search_requests"),
        "fetches": server.get("web_fetch_requests"),
    }
    if turns:
        table = load_price_table()
        rates = table.vendors["claude-code-native"]
        components = [
            _list_model_cost(
                turn.get("model"),
                _claude_usage_row(turn.get("usage")),
                table,
                on_date=date.fromisoformat(record["date"]),
            )["amount_usd"]
            for turn in turns
        ]
        if cost["basis"] == "none" and all(
            component is not None for component in components
        ):
            usd = sum(components)
            usd += (
                _count(counts["searches"]) * rates["usd_per_request"]["search:request"]
            )
            cost = _cost(usd, "computed_list", tool_price_source=rates["source"])
        elif cost["basis"] == "none":
            cost = _cost(profile.est_cost_usd, "estimate")
    failed_http = response is not None and response.status_code >= 300
    paused = [turn for turn in turns if turn.get("stop_reason") == "pause_turn"]
    final = None
    if failed_http:
        final = response.body
    elif turns and turns[-1].get("stop_reason") != "pause_turn":
        final = turns[-1]
    return _scrub(
        {
            **record,
            "kind": profile.kind,
            "status": status,
            "error_class": error,
            "items": [],
            "response": final,
            "paused_responses": paused,
            "resumes": resumes,
            "stop_reason": _dict(final).get("stop_reason"),
            "model": _dict(final).get("model"),
            "usage": usage,
            "tool_counts": counts,
            "cost": cost,
            "http_status": response.status_code if response is not None else None,
            "latency_ms": round((clock() - started) * 1000, 1),
            "ended_at": now(),
        },
        secret,
    )


def _claude_cli_events(captured):
    if captured and all(event.get("type") == "sew.raw_stdout" for event in captured):
        # --verbose with JSON can return an array of messages plus the result.
        try:
            parsed = json.loads("\n".join(event["text"] for event in captured))
        except ValueError:
            return captured
        return list(_objects(parsed))
    return captured


def _unit_credentials(harness, auth_mode):
    from ..kernel.runner import RunnerStop

    source = os.environ
    provisioned = source.get("WORK_UNIT_HARNESS")
    if not provisioned:
        raise RunnerStop("held", "sign_in_required")
    if provisioned != harness:
        raise RunnerStop("failed", "harness_mismatch")
    if harness == grok_harness.SPEC.id:
        home = source.get("GROK_HOME")
        if home and Path(home).is_absolute():
            return None, {"GROK_HOME": home}, []
        raise RunnerStop("held", "sign_in_required")
    codex = harness == codex_harness.SPEC.id
    if auth_mode == "api-key":
        key = source.get("OPENAI_API_KEY" if codex else "ANTHROPIC_API_KEY")
        if key:
            return key, {}, []
    elif codex:
        if home := source.get("CODEX_HOME"):
            try:
                tokens = json.loads((Path(home) / "auth.json").read_text())["tokens"]
            except (OSError, UnicodeError, ValueError, KeyError, TypeError):
                tokens = {}
            if (
                isinstance(tokens, dict)
                and isinstance(tokens.get("access_token"), str)
                and tokens["access_token"]
            ):
                return (
                    None,
                    {"CODEX_HOME": home},
                    [
                        token
                        for token in tokens.values()
                        if isinstance(token, str) and token
                    ],
                )
    elif token := source.get("ANTHROPIC_AUTH_TOKEN"):
        return None, {"ANTHROPIC_AUTH_TOKEN": token}, [token]
    raise RunnerStop("held", "sign_in_required")


def _claude_result_billable(event, usage):
    cost = event.get("total_cost_usd")
    if type(cost) in (int, float):
        return cost > 0
    turns = event.get("num_turns")
    return usage is None and type(turns) is int and turns > 0


def _unit_limits(limits, budget):
    tokens, seconds = budget
    if limits.max_total_tokens is not None:
        tokens = min(limits.max_total_tokens, tokens)
    return replace(
        limits,
        max_total_tokens=tokens,
        timeout_seconds=min(limits.timeout_seconds, seconds),
        boot_timeout_seconds=min(limits.boot_timeout_seconds, seconds),
    )


def _check_unit_outcome(outcome, summary, codex, secrets, *, billable):
    from ..judge_transport import (
        _WORK_UNIT_QUOTA,
        HarnessUsageLimit,
        _claude_usage_limit,
        _codex_refusal,
    )
    from ..kernel.model import retry_timestamp
    from ..kernel.runner import RunnerStop
    from ..live_harness import AUTH_ERROR_RE

    if outcome.cancelled:
        raise RunnerStop("cancelled")
    if outcome.budget_killed:
        raise RunnerStop("failed", "max_tokens_exhausted")
    refusal = (
        _codex_refusal(outcome, tuple(secrets))
        if codex
        else _claude_usage_limit(outcome, tuple(secrets))
    )
    if isinstance(refusal, HarnessUsageLimit):
        if billable:
            return True
        raise RunnerStop(
            "held", "provider_quota_exhausted", retry_timestamp(refusal.reset_at)
        )
    if outcome.exit_code != 0 or summary.reported_error:
        diagnostics = "\n".join((*summary.error_messages, outcome.stderr_tail))
        if refusal or AUTH_ERROR_RE.search(diagnostics):
            if billable:
                return True
            raise RunnerStop("held", "sign_in_required")
        if _WORK_UNIT_QUOTA.search(diagnostics):
            if billable:
                return True
            raise RunnerStop("held", "provider_quota_exhausted")
    return False


def harness_cell(
    profile,
    record,
    *,
    secret,
    clock,
    auth_mode="api-key",
    claude_broker_provider=None,
    unit_budget=None,
    cancelled=None,
):
    from ..harness import HarnessRunConfig
    from ..live_harness import (
        PROTOCOLS,
        child_environment,
        live_enabled,
        reported_model_ids,
        resolve_binary,
        resolve_live_limits,
        scrub_value,
        spawn_and_capture,
    )
    from .run import _answer_status, now

    if unit_budget is None and not live_enabled():
        return {
            **record,
            "status": "unavailable",
            "error_class": "live_harness_disabled",
        }
    params = record["request"]["body"]
    codex = profile.harness == codex_harness.SPEC.id
    record["timeout_s"] = profile.timeout_seconds
    if profile.operation == "research" or profile.harness == grok_harness.SPEC.id:
        budget = {
            key: params[key] for key in ("max_turns", "max_searches", "max_fetches")
        }
        record["budget"] = {**budget, "timeout_s": profile.timeout_seconds}
        enforcement = {**dict.fromkeys(budget, "advisory"), "timeout_s": "enforced"}
        if not codex:
            enforcement["max_turns"] = "enforced"
        record["budget_enforcement"] = enforcement
        prompt = (
            f"{params['brief']}\n\nUse at most {budget['max_turns']} turns, "
            f"{budget['max_searches']} web searches and {budget['max_fetches']} page fetches. "
            f"Return the cited answer within {profile.timeout_seconds:g} seconds."
        )
    else:
        prompt = params["brief"]
    record["request"]["body"] = {**params, "brief": prompt}
    if profile.harness == grok_harness.SPEC.id:
        from .grok import grok_cell

        return grok_cell(
            profile,
            record,
            prompt=prompt,
            clock=clock,
            unit_budget=unit_budget,
            cancelled=cancelled,
        )
    config = HarnessRunConfig(
        harness_id=profile.harness,
        provider_id="native",
        task_id=record["question_id"],
        mode="live",
        model_id=params["model"],
        timeout_seconds=profile.timeout_seconds,
        # Claude's JSON result can be the first stdout event, so use the cell wall clock.
        boot_timeout_seconds=profile.timeout_seconds if not codex else None,
        web_search_context_size=params.get("context_size"),
        native_reasoning_effort=params.get("reasoning_effort"),
        claude_native_read=False,
    )
    protocol = PROTOCOLS[profile.harness]
    started = clock()
    unit_env, unit_secrets = {}, []
    if unit_budget is not None:
        secret, unit_env, unit_secrets = _unit_credentials(profile.harness, auth_mode)
    secrets = [secret] if secret else []
    secrets.extend(unit_secrets)
    with TemporaryDirectory(prefix="sew-insight-") as directory:
        scratch = Path(directory)
        if unit_budget is not None and codex and auth_mode == "broker":
            # Reuse the isolated Codex home setup with the provided login.
            surface = prepare_arm_spawn(
                config, scratch, unit_env, harness_auth="account"
            )
        else:
            surface = prepare_arm_spawn(
                config, scratch, os.environ, harness_auth=auth_mode
            )
        env = child_environment(config, os.environ)
        for name in (
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "ANTHROPIC_BASE_URL",
            "OPENAI_API_KEY",
            "CODEX_API_KEY",
            "OPENAI_BASE_URL",
            "CODEX_HOME",
            "CLAUDE_CONFIG_DIR",
        ):
            env.pop(name, None)
        env.update(surface.env, HOME=directory, TMPDIR=directory)
        if auth_mode == "account" and not codex:
            # Claude Code's login is resolved by the CLI from the account home.
            for name in ("HOME", "CLAUDE_CONFIG_DIR"):
                if value := os.environ.get(name):
                    env[name] = value
        if unit_budget is None:
            load_gate.wait()  # Wait before obtaining per-spawn credentials.
        if unit_budget is not None and not codex:
            env.update(unit_env)
        if unit_budget is None and auth_mode == "broker":
            try:
                if codex:
                    home = Path(surface.env["CODEX_HOME"])
                    broker_auth.codex_home_auth(home, scratch / "broker-log")
                    tokens = json.loads(
                        (home / "auth.json").read_text(encoding="utf-8")
                    )["tokens"]
                    secrets.extend(
                        token
                        for token in tokens.values()
                        if isinstance(token, str) and token
                    )
                else:
                    claude_broker_provider = broker_auth.require_claude_provider(
                        claude_broker_provider
                    )
                    auth_env = broker_auth.claude_code_env(
                        scratch / "broker-log",
                        model_id=config.model_id,
                        provider=claude_broker_provider,
                    )
                    env.update(auth_env)
                    secrets.append(auth_env["ANTHROPIC_AUTH_TOKEN"])
            except broker_auth.BrokerAuthError:
                return {
                    **record,
                    "status": "unavailable",
                    "error_class": "harness_auth_failed",
                }
        binary = resolve_binary(config, os.environ)
        message_path = scratch / "last-message"
        if codex:
            if secret:
                env["CODEX_API_KEY"] = secret
            argv = protocol.argv(
                binary, replace(config, harness_args=surface.harness_args), message_path
            )
        else:
            if auth_mode != "account":
                env["CLAUDE_CONFIG_DIR"] = directory
            if secret:
                env["ANTHROPIC_API_KEY"] = secret
            env["CLAUDE_CODE_MAX_WEB_SEARCHES_PER_SESSION"] = str(
                params["max_searches"]
            )
            settings = scratch / "settings.json"
            settings.write_text('{"disableAllHooks":true}\n', encoding="utf-8")
            argv = [
                binary,
                *(
                    ["--bare"]
                    if auth_mode == "api-key"
                    else ["--setting-sources", "", "--settings", str(settings)]
                ),
                "--print",
                "--output-format",
                "json",
                "--verbose",
                "--no-session-persistence",
                "--model",
                config.model_id,
                "--max-turns",
                str(params["max_turns"]),
                *(
                    ["--max-budget-usd", str(params["max_budget_usd"])]
                    if secret
                    else []
                ),
                *surface.harness_args,
            ]
        limits = resolve_live_limits(config)
        if unit_budget is not None:
            limits = _unit_limits(limits, unit_budget)
        outcome = spawn_and_capture(
            argv,
            prompt=prompt,
            cwd=scratch,
            env=env,
            limits=limits,
            protocol=protocol,
            contract=surface.contract,
            **({"cancel_event": cancelled} if unit_budget is not None else {}),
        )
        events = [row["event"] for row in outcome.events]
        if not codex:
            events = _claude_cli_events(events)
        last = (
            message_path.read_text(encoding="utf-8")
            if codex and message_path.is_file()
            else None
        )

    summary = protocol.summarize(events, last)
    billed_refusal = False
    if unit_budget is not None:
        from ..kernel.runner import RunnerStop, model_matches_pin

        billable = auth_mode == "api-key" and (
            any(n > 0 for n in (summary.usage or {}).values())
            or any(
                event.get("type") == "turn.completed"
                or (
                    codex
                    and event.get("type") in {"item.started", "item.completed"}
                    and _dict(event.get("item")).get("type")
                    in {"web_search", "reasoning", "agent_message"}
                )
                or (
                    event.get("type") == "result"
                    and _claude_result_billable(event, summary.usage)
                )
                or (
                    event.get("type") == "assistant"
                    and any(
                        type(n) in (int, float) and n > 0
                        for n in _dict(
                            _dict(event.get("message")).get("usage")
                        ).values()
                    )
                )
                for event in events
            )
        )
        # A hold can replay the attempt. Return a cell receipt when the
        # transcript shows paid work so the caller can settle it.
        billed_refusal = _check_unit_outcome(
            outcome, summary, codex, secrets, billable=billable
        )
        serving_events = (
            events
            if codex
            else [event for event in events if event.get("type") == "assistant"]
        )
        if any(
            not model_matches_pin(config.model_id, served)
            for served in reported_model_ids(serving_events)
        ):
            raise RunnerStop("failed", "model_pin_mismatch")
    calls = provider_tool_calls(surface.contract, events)
    unique = Counter(
        name.casefold()
        for _, name in dict.fromkeys(
            (call_id or f"event-{index}", name)
            for index, (call_id, name) in enumerate(calls)
        )
    )
    tool_counts = {
        "searches": unique["web_search" if codex else "websearch"],
        "fetches": unique["webfetch"],
    }
    response = (
        (last if last and last.strip() else summary.final_text)
        if codex
        else next(
            (event for event in reversed(events) if event.get("type") == "result"), None
        )
    )
    cost = _cost(
        profile.reservation_usd,
        "estimate",
        reason="harness_budget_without_reported_cost",
    )
    if codex:
        actions = {}
        for index, event in enumerate(events):
            item = _dict(event.get("item"))
            if (
                event.get("type") == "item.completed"
                and item.get("type") == "web_search"
            ):
                actions[item.get("id") or index] = _dict(item.get("action")).get("type")
        fetches = sum(
            action in ("open_page", "find_in_page") for action in actions.values()
        )
        tool_counts = {
            "searches": len(actions) - fetches,
            "fetches": fetches,
            # An exec turn spans one prompt and all of its tool activity.
            "turns": sum(event.get("type") == "turn.completed" for event in events),
        }
        if auth_mode == "api-key":
            table = load_price_table()
            unit_price = table.vendors["openai"]
            fee = tool_counts["searches"] * unit_price["usd_per_request"]["web_search"]
            priced = _list_model_cost(
                config.model_id,
                summary.usage,
                table,
                on_date=date.fromisoformat(record["date"]),
            )
            tokens, reason = priced["amount_usd"], priced.get("reason")
            if len(actions) < unique["web_search"]:
                # A started call without a completed action may still bill.
                tokens = None
                reason = reason or "incomplete_web_search_meter"
            cost = _cost(
                tokens + fee if tokens is not None else max(profile.est_cost_usd, fee),
                "computed_list" if tokens is not None else "estimate",
                search_proxy_usd=fee,
                tool_price_source=unit_price["source"],
                **({"reason": reason} if reason else {}),
            )
    elif response is not None:
        billed = response.get("total_cost_usd")
        if type(billed) in (int, float) and math.isfinite(billed) and billed >= 0:
            cost = _cost(billed, "measured")
        server = _dict(_dict(response.get("usage")).get("server_tool_use"))
        tool_counts.update(
            searches=server.get("web_search_requests", tool_counts["searches"]),
            fetches=server.get("web_fetch_requests", tool_counts["fetches"]),
            turns=response.get("num_turns"),
        )

    status, error = "ok", None
    if outcome.spawn_error is not None:
        status, error, cost = "unavailable", "harness_spawn_error", _cost(0.0, "none")
    elif outcome.timed_out or outcome.boot_timed_out:
        status, error = "timeout", "harness_timeout"
    elif (
        outcome.capture_overflow
        or audit_transcript(surface.contract, events).contaminated
    ):
        status, error = "failed", "harness_capture_or_isolation"
    elif billed_refusal or outcome.exit_code != 0 or summary.reported_error:
        status, error = "failed", "harness_failed"
    elif (status := _answer_status(response if codex else summary.final_text)) != "ok":
        error = status
    if auth_mode != "api-key" and outcome.spawn_error is None:
        cost = _cost(0.0, "subscription")
    result = {
        **record,
        **(
            {"claude_broker_provider": claude_broker_provider}
            if not codex
            and auth_mode == "broker"
            and outcome.spawn_error is None
            and outcome.spawn_errno is None
            else {}
        ),
        "kind": profile.kind,
        "status": status,
        "error_class": error,
        "items": [],
        "model": config.model_id,
        "reported_models": reported_model_ids(events),
        "response": scrub_value(response),
        "harness_events": scrub_value(events),
        "tool_counts": tool_counts,
        "usage": summary.usage,
        "cost": cost,
        **(
            {
                "stop_reason": _dict(response).get("subtype"),
            }
            if not codex
            else {"context_size": config.web_search_context_size}
        ),
        "latency_ms": round((clock() - started) * 1000, 1),
        "ended_at": now(),
    }
    for token in secrets:
        result = _scrub(result, token)
    return result


def _gemini_metadata(profile, body, cost, table):
    evidence = usage_evidence(body)
    counts = {"unique_queries": evidence.get("grounding_query_count", 0)}
    fields = {
        "model": body.get("modelVersion")
        or body.get("model")
        or profile.params.get("model"),
        "usage": _dict(body.get("usage")) or _dict(body.get("usageMetadata")),
        "tool_counts": counts,
    }
    searches = cost.get("tool_counts", {}).get("searches")
    if searches is not None:
        counts["searches"] = searches
        rate = (
            table.vendors.get("gemini", {})
            .get("usd_per_request", {})
            .get("google_search")
        )
        if rate is not None:
            fields["grounding_list_usd"] = searches * rate
    return fields


def http_metadata(profile, final, run_date, cost, table):
    """Keep vendor citations, responses, and usage in their original shapes."""
    body = _dict(final)
    if profile.arm == "gemini":
        return _gemini_metadata(profile, body, cost, table)
    outputs = list(_objects(body.get("output")))
    counts = Counter(
        _dict(item.get("action")).get("type")
        for item in outputs
        if item.get("type") == "web_search_call" and item.get("status") == "completed"
    )
    usage = _dict(body.get("usage"))
    server = _dict(
        body.get("server_side_tool_usage") or usage.get("server_side_tool_usage")
    )
    searches = server.get(
        "web_search", server.get("SERVER_SIDE_TOOL_WEB_SEARCH", counts["search"])
    )
    fields = {
        "model": body.get("model") or profile.params.get("model"),
        "usage": usage,
        "tool_counts": {
            "searches": searches,
            "pages_opened": counts["open_page"],
            "finds_in_page": counts["find_in_page"],
        },
        **({"server_side_tool_usage": server} if server else {}),
    }
    if profile.arm == "openai-responses":
        fields["url_citations"] = [
            annotation
            for item in outputs
            for content in _objects(item.get("content"))
            for annotation in _objects(content.get("annotations"))
            if annotation.get("type") == "url_citation"
        ]
    if (
        cost["basis"] == "estimate"
        and type(usage.get("input_tokens")) is int
        and type(usage.get("output_tokens")) is int
    ):
        table = load_price_table()
        rates = table.vendors[profile.credential]
        cached = _count(_dict(usage.get("input_tokens_details")).get("cached_tokens"))
        priced = _list_model_cost(
            fields["model"],
            {
                "input": max(0, usage["input_tokens"] - cached),
                "cached_input": cached,
                "output": usage["output_tokens"],
                "reasoning": 0,
            },
            table,
            on_date=date.fromisoformat(run_date),
        )
        tokens = priced["amount_usd"]
        fee = _count(searches) * rates["usd_per_request"]["web_search"]
        fields["cost"] = _cost(
            tokens + fee if tokens is not None else max(cost["usd"], fee),
            "computed_list" if tokens is not None else "estimate",
            tool_price_source=rates["source"],
            **({"reason": priced["reason"]} if tokens is None else {}),
        )
    return fields
