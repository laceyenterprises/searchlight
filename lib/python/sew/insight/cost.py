"""Price vendor receipts and observed usage from live or stored insight cells."""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterable, Mapping
from datetime import date
from typing import Any
from urllib.parse import urlsplit

from ..cost_model import PriceTable, model_cost
from ..meter_pricing import measured_spend
from .catalog import SUCCESS_STATES, Profile

FREE_ALLOWANCE = "list (free allowance used)"
COUNTED_QUERIES = "list (queries counted)"
_BRAVE_STREAMED_COST = re.compile(
    r'\\?"X-Request-Total-Cost\\?"\s*:\s*([0-9]+(?:\.[0-9]+)?)'
)
_RECEIPT_FIELDS = (
    "costDollars",
    "creditsUsed",
    "usage",
    "total_cost_usd",
    "model",
    "modelVersion",
    "usageMetadata",
    "server_side_tool_usage",
    "status",
    "effort_used",
    "processor",
)


def number(value: Any) -> float | int | None:
    if type(value) in (float, int) and 0 <= value <= sys.float_info.max:
        return value
    return None


def _mapping(value: Any) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _objects(value: Any) -> list[Mapping]:
    return (
        [item for item in value if isinstance(item, Mapping)]
        if isinstance(value, list)
        else []
    )


def stream_frames(body: str) -> Iterable[Mapping]:
    for line in body.splitlines():
        if not line.startswith("data:"):
            continue
        try:
            frame = json.loads(line[5:])
        except ValueError:
            continue
        if isinstance(frame, Mapping):
            yield frame


def brave_event(body: str, tag: str) -> dict[str, Any]:
    """Read the last complete usage or progress block from Brave's SSE stream."""
    chunks = []
    for frame in stream_frames(body):
        for choice in _objects(frame.get("choices")):
            content = _mapping(choice.get("delta") or choice.get("message")).get(
                "content"
            )
            if isinstance(content, str):
                chunks.append(content)
    for text in ("".join(chunks), body):
        blocks = re.findall(rf"<{tag}>(.*?)</{tag}>", text, re.DOTALL)
        for block in reversed(blocks):
            for candidate in (block, block.replace(r"\"", '"')):
                try:
                    value = json.loads(candidate)
                except ValueError:
                    continue
                if isinstance(value, dict):
                    return value
    if tag == "usage":
        costs = _BRAVE_STREAMED_COST.findall(
            "".join(chunks)
        ) or _BRAVE_STREAMED_COST.findall(body)
        if costs:
            return {"X-Request-Total-Cost": float(costs[-1])}
    return {}


def usage_evidence(body: Any) -> dict[str, Any]:
    """Retain billing fields even when the full response is truncated or omitted."""
    if isinstance(body, str):
        usage = brave_event(body, "usage")
        return {"usage": usage} if usage else {}
    body = _mapping(body)
    evidence = {key: body[key] for key in _RECEIPT_FIELDS if body.get(key) is not None}
    run = _mapping(body.get("run"))
    if run:
        evidence["run"] = {
            k: run[k] for k in ("status", "processor", "usage") if k in run
        }
    effort = _mapping(body.get("metadata")).get("effort_used")
    if effort is not None:
        evidence.setdefault("effort_used", effort)
    if isinstance(body.get("results"), list):
        evidence["result_count"] = len(body["results"])
    output = (
        _objects(body.get("output"))
        + _objects(body.get("outputs"))
        + _objects(body.get("steps"))
    )
    if "total_tool_use_tokens" in _mapping(evidence.get("usage")) and any(
        isinstance(body.get(key), list) for key in ("steps", "outputs", "output")
    ):
        tool_steps = {
            "google_search_call": "google_search",
            "google_search_result": "google_search",
            "url_context_call": "url_context",
            "url_context_result": "url_context",
        }
        evidence["interaction_tools"] = sorted(
            {
                tool_steps[kind]
                for item in output
                if isinstance(kind := item.get("type"), str) and kind in tool_steps
            }
        )
    if isinstance(body.get("output"), list):
        evidence["web_search_calls"] = [
            {
                "action": _mapping(item.get("action")).get("type"),
                "status": item.get("status"),
            }
            for item in output
            if item.get("type") == "web_search_call"
        ]
    query_lists = [
        metadata["webSearchQueries"]
        for candidate in _objects(body.get("candidates"))
        if isinstance(
            (metadata := _mapping(candidate.get("groundingMetadata"))).get(
                "webSearchQueries"
            ),
            list,
        )
    ]
    unnamed_searches = 0
    for item in output:
        if item.get("type") != "google_search_call":
            continue
        args = _mapping(item.get("arguments"))
        queries = args["queries"] if isinstance(args.get("queries"), list) else []
        query_lists.append(queries)
        unnamed_searches += not any(
            isinstance(query, str) and query.strip() for query in queries
        )
    # A Google Search step with no query text proves a search ran but not how many.
    # Leave the count unknown then; zero is only for a response with no search at all.
    if not unnamed_searches and (
        query_lists
        or "usageMetadata" in evidence
        or (
            isinstance(body.get("steps"), list) or isinstance(body.get("outputs"), list)
        )
    ):
        evidence["grounding_query_count"] = len(
            {
                query.strip()
                for group in query_lists
                for query in group
                if isinstance(query, str) and query.strip()
            }
        )
    return evidence


def billing_request(url: str, body: Mapping) -> dict[str, Any]:
    # Keep billing selectors without request text, URLs to fetch, or headers.
    path = urlsplit(url).path
    options = {k: body[k] for k in ("model", "mode", "maxCredits") if k in body}
    if path.endswith(":generateContent"):
        options.setdefault(
            "model", path.rsplit("/", 1)[-1].removesuffix(":generateContent")
        )
    if path.endswith("/interactions"):
        options["url_context_enabled"] = any(
            tool.get("type") == "url_context" for tool in _objects(body.get("tools"))
        )
    return {"path": path, **options}


def _parallel_cost(
    evidence: Mapping, request: Mapping, table: PriceTable, *, list_only=False
) -> float | None:
    entry = table.vendors.get("parallel-web", {})
    rates = entry.get("usd_per_request", {})
    run = _mapping(evidence.get("run"))
    processor = run.get("processor", evidence.get("processor"))
    status = run.get("status", evidence.get("status"))
    effort = evidence.get("effort_used")
    usage = evidence.get("usage", run.get("usage"))
    if not isinstance(usage, list) or not usage:
        # For Tasks and Responses, successful completion itself is the unit.
        if request.get("path", "").endswith("/tasks/runs"):
            if status in ("failed", "cancelled", "canceled"):
                return 0.0
            return rates.get(f"task:{processor}") if status in SUCCESS_STATES else None
        if status in SUCCESS_STATES and effort:
            return rates.get(f"responses:{effort}")
        return None

    total = 0.0
    search_count = 0
    explicit_extra = False
    for sku in usage:
        sku = _mapping(sku)
        count = number(sku.get("count"))
        if count is None:
            return None
        amount = None if list_only else number(sku.get("cost_usd"))
        name = sku.get("name")
        if name == "sku_search":
            if amount is None:
                search_count += count
            rate = rates.get(f"search:{request.get('mode', 'advanced')}")
        elif name in ("sku_extract", "sku_extract_url"):
            rate = rates.get("extract:page")
        elif name == "sku_search_additional_result":
            explicit_extra = True
            rate = entry.get("usd_per_additional_result")
        elif name == "sku_task_run":
            rate = rates.get(f"task:{processor}")
        elif name == "sku_responses":
            rate = rates.get(f"responses:{effort}")
        else:
            rate = None
        if amount is None and rate is None:
            return None
        total += amount if amount is not None else count * rate
    if (
        not explicit_extra
        and search_count
        and isinstance(result_count := evidence.get("result_count"), int)
    ):
        extra_count = max(0, result_count - 10 * search_count)
        extra_rate = entry.get("usd_per_additional_result")
        if extra_count and extra_rate is None:
            return None
        total += extra_count * (extra_rate or 0)
    return total


def valid_token_counts(*counts: Any) -> bool:
    return all(type(count) is int and count >= 0 for count in counts)


def harness_usage_call(usage, model):
    """Convert disjoint harness counters to the receipt's inclusive buckets."""
    if not valid_token_counts(
        usage.get("input"),
        usage.get("output"),
        usage.get("cached_input", 0),
        usage.get("reasoning", 0),
        usage.get("cache_write") or 0,
    ):
        return None
    cached = usage.get("cached_input", 0)
    return {
        "model": model,
        "tokens_in": usage["input"] + cached,
        "tokens_out": usage["output"] + usage.get("reasoning", 0),
        "tokens_cached": cached,
        "tokens_cache_write": usage.get("cache_write"),
    }


def gemini_price_as_of(table: PriceTable, model: Any) -> str | None:
    vendor = table.vendors.get("gemini", {})
    model_entry = table.models.get(model, {}) if isinstance(model, str) else {}
    dates = (entry.get("as_of") for entry in (vendor, model_entry))
    return min((value for value in dates if value is not None), default=None)


def grounding_search_count(usage: Any) -> int | None:
    """Count Google Search calls from an Interactions ``grounding_tool_count``.

    The field is a list of ``{"type", "count"}`` entries. A mapping of type to
    count and a bare integer are read too. Explicit Google Search entries are
    validated independently of malformed siblings. A valid counter for other
    tools only means zero searches. If the search count is unavailable, callers can use visible queries.
    """
    value = _mapping(usage).get("grounding_tool_count")
    if type(value) is int:
        return value if value >= 0 else None
    if isinstance(value, Mapping):
        entries = [{"type": kind, "count": count} for kind, count in value.items()]
    elif isinstance(value, list):
        entries = value
    else:
        return None
    search_entries = [
        entry
        for entry in entries
        if isinstance(entry, Mapping) and entry.get("type") == "google_search"
    ]
    # Siblings are only validated when no Google Search entry was found, so an
    # unrelated malformed element cannot discard an established search count.
    if any(not valid_token_counts(entry.get("count")) for entry in search_entries) or (
        not search_entries
        and any(
            not isinstance(entry, Mapping)
            or not isinstance(entry.get("type"), str)
            or not entry["type"].strip()
            or not valid_token_counts(entry.get("count"))
            for entry in entries
        )
    ):
        return None
    return sum(entry["count"] for entry in search_entries)


def _native_tokens(
    vendor: str, evidence: Mapping, *, url_context_enabled: bool | None = None
) -> tuple[dict, dict, bool]:
    usage = _mapping(evidence.get("usage"))
    input_tokens, output = usage.get("input_tokens"), usage.get("output_tokens")
    cached = _mapping(usage.get("input_tokens_details")).get("cached_tokens", 0)
    cache_write = 0
    thinking = 0
    tool_counts = {}
    complete = True
    if vendor == "anthropic":
        cached = usage.get("cache_read_input_tokens", 0)
        cache_write = usage.get("cache_creation_input_tokens", 0)
        tool = _mapping(usage.get("server_tool_use"))
        tool_counts = {
            "searches": tool.get("web_search_requests", 0),
            "fetches": tool.get("web_fetch_requests", 0),
        }
    elif vendor == "openai":
        actions = [
            call.get("action")
            for call in _objects(evidence.get("web_search_calls"))
            if call.get("status") not in ("failed", "cancelled", "canceled")
        ]
        tool_counts = {
            "searches": actions.count("search"),
            "pages_opened": actions.count("open_page"),
            "find_in_page": actions.count("find_in_page"),
        }
    elif vendor == "xai":
        details = _mapping(
            evidence.get("server_side_tool_usage", usage.get("server_side_tool_usage"))
        )
        searches = next(
            (
                details[key]
                for key in (
                    "web_search",
                    "web_search_calls",
                    "SERVER_SIDE_TOOL_WEB_SEARCH",
                )
                if key in details
            ),
            None,
        )
        if searches is None:
            # The Insight xAI profile enables web_search as its only tool.
            searches = usage.get("num_server_side_tools_used")
        tool_counts = {"searches": searches}
    else:
        searches = grounding_search_count(usage)
        if searches is None:
            searches = evidence.get("grounding_query_count")
            if not searches and (
                "grounding_tool_count" in usage
                # An earlier receipt booked zero for a search step with no query text.
                or "google_search" in (evidence.get("interaction_tools") or [])
            ):
                searches = None
        if searches is not None:
            tool_counts = {"searches": searches}
        cloud = "usageMetadata" in evidence
        if cloud:
            usage = _mapping(evidence["usageMetadata"])
            input_tokens, output = (
                usage.get("promptTokenCount"),
                usage.get("candidatesTokenCount"),
            )
            tool_input = usage.get("toolUsePromptTokenCount", 0)
            cached, thinking = (
                usage.get("cachedContentTokenCount", 0),
                usage.get("thoughtsTokenCount", 0),
            )
        else:
            input_tokens, output = (
                usage.get("total_input_tokens"),
                usage.get("total_output_tokens"),
            )
            cached, thinking = (
                usage.get("total_cached_tokens", 0),
                usage.get("total_thought_tokens", 0),
            )
            tool_input = usage.get("total_tool_use_tokens", 0)

        prompt_known = valid_token_counts(input_tokens, cached)
        complete = prompt_known and valid_token_counts(output, thinking, tool_input)
        output = output if valid_token_counts(output) else 0
        thinking = thinking if valid_token_counts(thinking) else 0
        cached = cached if valid_token_counts(cached) else 0
        if not prompt_known:
            # Without both counts, the uncached prompt allocation is unknown.
            input_tokens = cached
        elif cached > input_tokens:
            if cloud:
                # Cloud prompt totals include cache. Retain the known cache charge.
                input_tokens = cached
                complete = False
            else:
                # Cached tokens cannot be part of a smaller Interactions prompt count.
                input_tokens += cached
        elif cached and not cloud:
            # Treat the Interactions prompt as cache-inclusive for the lower bound.
            complete = False

        if not valid_token_counts(tool_input):
            tool_input = 0
        elif tool_input and not cloud:
            tools = evidence.get("interaction_tools")
            if tools == ["google_search"] or (
                url_context_enabled is False and "url_context" not in (tools or [])
            ):
                tool_input = 0
            elif tools != ["url_context"] or searches:
                tool_input = 0
                complete = False
        input_tokens += tool_input
    if any(
        type(n) is not int or n < 0
        for n in (input_tokens, output, cached, cache_write, thinking)
    ):
        return {}, tool_counts, False
    uncached = (
        input_tokens + cache_write if vendor == "anthropic" else input_tokens - cached
    )
    if uncached < 0:
        return {}, tool_counts, False
    tokens = {
        "input": uncached,
        "output": output + thinking,
        "cached_input": cached,
        "cache_write": cache_write,
        "accounting_source": "response",
    }
    if vendor == "anthropic":
        creation = _mapping(usage.get("cache_creation"))
        tokens.update(
            cache_write_5m=creation.get("ephemeral_5m_input_tokens", 0),
            cache_write_1h=creation.get("ephemeral_1h_input_tokens", 0),
        )
    return tokens, tool_counts, complete


def _native_cost(
    vendor: str,
    evidence: Mapping,
    request: Mapping,
    table: PriceTable,
    *,
    on_date: date | None = None,
) -> tuple[float | None, dict, bool]:
    tokens, counts, complete = _native_tokens(
        vendor, evidence, url_context_enabled=request.get("url_context_enabled")
    )
    model = (
        evidence.get("modelVersion") or evidence.get("model") or request.get("model")
    )
    component = model_cost(
        model if isinstance(model, str) else None, tokens, table, on_date=on_date
    )
    amount = component["amount_usd"] if component["basis"] == "inferred" else None
    fee, fees_complete = native_tool_cost(vendor, counts, table)
    complete = complete and amount is not None and fees_complete
    if vendor != "gemini" and (amount is None or not fees_complete):
        return None, counts, False
    if fee:
        amount = (amount or 0.0) + fee
    return amount, counts, complete


def native_tool_cost(vendor, counts, table):
    if vendor == "anthropic":
        rates = table.vendors.get("claude-code-native", {}).get("usd_per_request", {})
        fees = {
            "searches": rates.get("search:request"),
            "fetches": rates.get("fetch:request"),
        }
    else:
        rates = table.vendors.get(vendor, {}).get("usd_per_request", {})
        fees = {
            "searches": rates.get(
                "google_search" if vendor == "gemini" else "web_search"
            )
        }
    amount = 0.0
    complete = vendor == "gemini" or all(number(n) is not None for n in counts.values())
    for kind, rate in fees.items():
        count = number(counts.get(kind))
        if count is None or (count and rate is None):
            complete = False
        elif count and rate is not None:
            amount += count * rate
    return amount, complete


def _gemini_estimate_reason(
    profile: Profile, evidence: Mapping, request: Mapping, table: PriceTable
) -> str:
    """Say why a Gemini cell keeps its estimate instead of priced usage."""
    model = (
        evidence.get("modelVersion") or evidence.get("model") or request.get("model")
    )
    agent = evidence.get("agent") or profile.params.get("agent")
    if isinstance(model, str) and model in table.models:
        return f"usage for {model} is incomplete or malformed"
    if isinstance(agent, str) and (not isinstance(model, str) or model == agent):
        return (
            f"no published rate for agent {agent}: the pricing page bills agent "
            "inference at standard list rates without naming the model or giving "
            "a per-token or per-task agent rate"
        )
    return (
        f"no published rate for model {model if isinstance(model, str) else 'unknown'}"
    )


def _native_vendor(profile: Profile) -> str | None:
    for prefix, vendor in (
        ("claude", "anthropic"),
        ("anthropic", "anthropic"),
        ("openai", "openai"),
        ("xai", "xai"),
        ("gemini", "gemini"),
        ("google", "gemini"),
    ):
        if profile.arm.startswith(prefix):
            return vendor
    return None


def reported_usd(evidence, vendor):
    raw_usage = evidence.get("usage")
    usage = _mapping(raw_usage)
    if (
        vendor == "xai"
        and (ticks := number(usage.get("cost_in_usd_ticks"))) is not None
    ):
        return ticks / 10_000_000_000
    for key in ("total_cost_usd", "X-Request-Total-Cost"):
        if (amount := number(evidence.get(key, usage.get(key)))) is not None:
            return amount
    if vendor == "parallel":
        skus = (
            raw_usage
            if raw_usage is not None
            else _mapping(evidence.get("run")).get("usage")
        )
        if isinstance(skus, list) and skus:
            amounts = [number(_mapping(sku).get("cost_usd")) for sku in skus]
            if all(amount is not None for amount in amounts):
                return sum(amounts)
    return number(measured_spend([evidence]).get("provider_cost", {}).get("total"))


def price_usage(
    profile: Profile,
    calls: list[dict],
    billed_calls: int,
    table: PriceTable,
    *,
    on_date: date | None = None,
    list_only: bool = False,
) -> dict[str, Any]:
    """Total one receipt per billed call, estimating any cell with incomplete usage."""
    credit_price = profile.credit_price(table)
    usd, credits, priced, allowance_usd = 0.0, 0.0, 0, 0.0
    basis = "measured"
    extra: dict[str, Any] = {}
    for call in calls:
        complete = True
        evidence, request = call["response"], call["request"]
        spend = measured_spend([evidence])
        vendor = _native_vendor(profile)
        direct = None if list_only else reported_usd(evidence, vendor)
        amount = None
        if vendor:
            token_amount, counts, native_complete = _native_cost(
                vendor,
                evidence,
                request,
                table,
                on_date=on_date,
            )
            if counts:
                extra["tool_counts"] = {
                    key: extra.get("tool_counts", {}).get(key, 0) + n
                    for key, value in counts.items()
                    if (n := number(value)) is not None
                }
        units = number(spend.get("provider_units", {}).get("credits_used"))
        if units is not None and "credit_usd" in credit_price:
            credits += units
        if direct is not None:
            amount = direct
        elif units is not None and "credit_usd" in credit_price:
            amount = units * credit_price["credit_usd"]
            if (
                units == 0
                and profile.arm == "firecrawl"
                and profile.operation == "research"
                and evidence.get("status") in SUCCESS_STATES
                and profile.est_cost_usd > 0
            ):
                basis = FREE_ALLOWANCE
                limit = number(request.get("maxCredits"))
                extra["list_price_source"] = "profile estimate"
                amount = profile.est_cost_usd
                if limit:
                    amount = limit * credit_price["credit_usd"]
                    extra.update(
                        list_credits=limit, list_price_source="request.maxCredits"
                    )
                allowance_usd += amount
        elif profile.arm == "parallel":
            amount = _parallel_cost(evidence, request, table, list_only=list_only)
        elif vendor:
            amount = token_amount
            complete = native_complete
            if vendor == "gemini":
                basis = COUNTED_QUERIES
                entry = table.vendors.get("gemini", {})
                if complete:
                    extra["price_source"] = entry.get("source")
                    model = (
                        evidence.get("modelVersion")
                        or evidence.get("model")
                        or request.get("model")
                    )
                    as_of = gemini_price_as_of(table, model)
                    if as_of is not None:
                        extra["price_as_of"] = min(
                            as_of, extra.get("price_as_of", as_of)
                        )
                else:
                    extra["estimate_reason"] = _gemini_estimate_reason(
                        profile, evidence, request, table
                    )
        if amount is not None:
            usd += amount
            priced += int(complete)
    if priced < billed_calls:
        extra.pop("price_source", None)
        extra.pop("price_as_of", None)
        usd, basis = (
            max(usd - allowance_usd, profile.est_cost_usd) + allowance_usd,
            "estimate",
        )
    return {
        "usd": usd,
        "basis": basis,
        "credits": credits,
        "usage": calls,
        "billed_calls": billed_calls,
        **({"marginal_usd": usd - allowance_usd} if allowance_usd else {}),
        **credit_price,
        **extra,
    }
