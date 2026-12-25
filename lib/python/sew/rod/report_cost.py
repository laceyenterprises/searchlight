"""Content-free call metering and the finished report's USD receipt."""

import math

from ..cost_model import model_cost, vendor_call, vendor_call_cost
from ..insight.cost import (
    COUNTED_QUERIES,
    FREE_ALLOWANCE,
    _mapping,
    _native_tokens,
    native_tool_cost,
    number,
    price_usage,
    reported_usd,
)
from ..insight.native import _list_model_cost

from .retention import TOKEN_KINDS

NATIVE_PROVIDERS = {"anthropic", "openai", "xai", "gemini"}


def token_counts(usage):
    return {
        kind: count
        for kind, count in usage.items()
        if kind
        in {
            "input",
            "output",
            "reasoning",
            "cached_input",
            "cache_read",
            "cache_write",
            "cache_write_5m",
            "cache_write_1h",
            "cache_write_30m",
            "cache_write_12h",
        }
        and type(count) is int
        and count >= 0
    }


def unit_receipt_tokens(tokens):
    """Convert disjoint pool counts to the receipt's token breakdown."""
    counts = {kind: tokens[kind] for kind in TOKEN_KINDS if kind in tokens}
    if "cache_read" in tokens:
        counts["cached_input"] = tokens["cache_read"]
    if "input" in counts:
        counts["input"] += tokens.get("cache_write", 0)
    return counts


def response_tokens(provider, evidence, *, chat=False, url_context_enabled=None):
    usage = _mapping(evidence.get("usage"))
    if chat and provider == "openai":
        evidence = {
            **evidence,
            "usage": {
                "input_tokens": usage.get("prompt_tokens"),
                "output_tokens": usage.get("completion_tokens"),
                "input_tokens_details": usage.get("prompt_tokens_details"),
            },
        }
    tokens, tools, complete = _native_tokens(
        provider, evidence, url_context_enabled=url_context_enabled
    )
    details = usage.get(
        "completion_tokens_details"
        if chat and provider == "openai"
        else "output_tokens_details"
    )
    reasoning = _mapping(details).get("reasoning_tokens")
    if provider == "gemini":
        reasoning = _mapping(evidence.get("usageMetadata")).get(
            "thoughtsTokenCount", usage.get("total_thought_tokens")
        )
    elif provider == "anthropic":
        reasoning = _mapping(details).get("thinking_tokens")
    if type(reasoning) is int and reasoning >= 0:
        # API meters include reasoning in billable output. Retain the breakdown.
        tokens["reasoning"] = reasoning
    return tokens, tools, complete


def _disjoint(tokens):
    if "output" in tokens and "reasoning" in tokens:
        return {**tokens, "output": max(0, tokens["output"] - tokens["reasoning"])}
    return tokens


def call_charge(
    role,
    provider,
    *,
    model=None,
    setup=None,
    tokens=None,
    billed=None,
    collection=False,
    model_call=False,
):
    return {
        "role": role,
        "provider": provider,
        **({"model": model} if model else {}),
        **({"setup": setup} if setup else {}),
        "tokens": token_counts(tokens or {}),
        "billed_usd": billed,
        **({"collection_list_usd": None} if collection else {}),
        **({"model_list_usd": None} if model_call else {}),
    }


def _record_model_price(entry, price):
    if price["basis"] == "inferred":
        entry["model_list_usd"] = price["amount_usd"]
    elif price["amount_usd"] is not None:
        entry["model_list_estimate_usd"] = price["amount_usd"]
        entry["model_price_note"] = price["pricing_note"]


def model_charge(role, target, evidence, table, *, on_date):
    tokens, _, complete = response_tokens(target.provider, evidence, chat=True)
    pricing = model_cost(target.model, tokens, table, on_date=on_date)
    entry = call_charge(
        role,
        target.provider,
        model=target.model,
        tokens=_disjoint(tokens),
        model_call=True,
        billed=reported_usd(evidence, target.provider),
    )
    if complete:
        _record_model_price(entry, pricing)
    # Preserve existing budget accounting based on the bench's cost component.
    # The meter gets the same separated output and reasoning counts as the row.
    return pricing["amount_usd"] if complete else None, _disjoint(tokens), entry


def _collection_tariff(profile, call, table):
    """Price an observed request only where the response and profile pin its fee."""
    evidence, request = call["response"], call["request"]
    provider = profile.credential
    path = request.get("path", "")
    count = evidence.get("result_count")
    extra = 0
    profile_price = table.search_profiles.get(profile.arm_id, {})
    if profile_price.get("meter") == "unpriced":
        return None
    if provider == "brave" and profile.operation == "search":
        tier = "search:request"
    elif provider == "brave-answers" and profile.operation == "answers":
        tier = "answers:request"
    elif provider == "perplexity" and path.endswith("/search"):
        tier = (
            "search:fast"
            if profile.params.get("search_mode") == "fast"
            else "search:web"
        )
    elif provider == "exa" and path.endswith("/search") and type(count) is int:
        if profile.params.get("contents", {}).get("text"):
            # The tariff does not say whether in-search text bills as Contents.
            return None
        tier = f"search:{profile.params.get('type', 'auto')}"
        extra = max(0, count - 10)
    elif (
        provider == "exa"
        and profile.operation == "research"
        and evidence.get("status")
        in {
            "completed",
            "succeeded",
        }
    ):
        tier = f"agent:{profile.params.get('effort')}"
    elif provider == "parallel-web" and path.endswith("/search") and type(count) is int:
        tier = f"search:{request.get('mode', 'advanced')}"
        extra = max(0, count - 10)
    else:
        return None
    return vendor_call_cost(
        vendor_call(
            provider_id=provider,
            status="ok",
            ended_at=None,
            pricing_tier=tier,
            provider_units={"requests": 1, "additional_results": extra},
        ),
        table,
    )["amount_usd"]


def collection_charge(entry, profile, calls, table, *, on_date):
    """Price a synchronous request or one logical polled task from its meters."""
    tokens = {}
    if "model_list_usd" in entry:
        if len(calls) != 1:
            return tokens, entry
        evidence, request = calls[0]["response"], calls[0]["request"]
        tokens, tools, complete = response_tokens(
            entry["provider"],
            evidence,
            url_context_enabled=request.get("url_context_enabled"),
        )
        pricing = model_cost(entry.get("model"), tokens, table, on_date=on_date)
        if complete:
            _record_model_price(entry, pricing)
        fees, complete = native_tool_cost(entry["provider"], tools, table)
        if complete:
            entry["collection_list_usd"] = fees
        entry["tokens"] = token_counts(_disjoint(tokens))
    elif calls:
        price = price_usage(
            profile, calls, len(calls), table, on_date=on_date, list_only=True
        )
        if price["basis"] in {"measured", COUNTED_QUERIES}:
            entry["collection_list_usd"] = price["usd"]
        elif price["basis"] == FREE_ALLOWANCE:
            entry["collection_list_estimate_usd"] = price["usd"]
        else:
            tariff = [_collection_tariff(profile, call, table) for call in calls]
            if all(amount is not None for amount in tariff):
                entry["collection_list_usd"] = math.fsum(tariff)
        # Some research endpoints expose token meters even when the tariff
        # bundles model work or omits the identity of the billed model.
        for call in calls:
            usage = _mapping(call["response"].get("usage"))
            for kind, fields in (
                ("input", ("input_tokens", "prompt_tokens")),
                ("output", ("output_tokens", "completion_tokens")),
                ("reasoning", ("reasoning_tokens",)),
            ):
                count = next((usage[key] for key in fields if key in usage), None)
                if type(count) is int and count >= 0:
                    tokens[kind] = tokens.get(kind, 0) + count
        if tokens:
            entry["tokens"] = _disjoint(tokens)
            entry["model_list_usd"] = None
            if {
                "input",
                "output",
            } <= tokens.keys() and profile.credential == "brave-answers":
                rates = table.vendors.get("brave-answers", {})
                input_rate = rates.get("input_usd_per_mtok")
                output_rate = rates.get("output_usd_per_mtok")
                if input_rate is not None and output_rate is not None:
                    entry["model_list_usd"] = (
                        tokens["input"] * input_rate + tokens["output"] * output_rate
                    ) / 1_000_000
    bills = [reported_usd(call["response"], entry["provider"]) for call in calls]
    if bills and all(amount is not None for amount in bills):
        entry["billed_usd"] = math.fsum(bills)
    return _disjoint(tokens), entry


_MESSAGES_USAGE = {
    "input_tokens": "input",
    "cache_read_input_tokens": "cached_input",
    "output_tokens": "output",
}


def harness_charge(entry, cell, table, *, on_date):
    usage = _mapping(cell.get("usage"))
    if "output" not in usage and "output_tokens" in usage:
        # The Grok harness reports Messages-style counts; input excludes cache reads.
        usage = {
            bucket: usage[key]
            for key, bucket in _MESSAGES_USAGE.items()
            if key in usage
        }
    if "output" in usage:
        component = _list_model_cost(entry.get("model"), usage, table, on_date=on_date)
        _record_model_price(entry, component)
    cost = cell.get("cost", {})
    if cost.get("basis") == "measured":
        entry["billed_usd"] = number(cost.get("usd"))
    fees = number(cost.get("search_proxy_usd"))
    if fees is None and entry["provider"] in NATIVE_PROVIDERS:
        amount, complete = native_tool_cost(
            entry["provider"], cell.get("tool_counts", {}), table
        )
        if complete:
            fees = amount
    entry.update(collection_list_usd=fees, tokens=token_counts(usage))
    return usage, entry


def _amounts(values):
    known = [value for value in values if number(value) is not None]
    subtotal = math.fsum(known) if known or not values else None
    return {
        "usd": subtotal if len(known) == len(values) else None,
        "known_usd": subtotal,
    }


def cost_receipt(receipt, pool_cost, *, keys):
    priced_units = {call.get("unit") for call in receipt["calls"]}
    calls = [
        *receipt["calls"],
        *(
            {
                **call_charge(
                    "preflight",
                    fee["provider"],
                    tokens=fee["tokens"],
                    billed=fee.get("billed_usd"),
                    collection=True,
                ),
                "route": fee["route"],
                "collection_list_usd": fee["usd"],
            }
            for fee in receipt["collection_fees"]
        ),
        *(
            {
                **call_charge(
                    unit["role"], None, tokens=unit["tokens"], model_call=True
                ),
                "unit": unit["unit"],
            }
            for unit in pool_cost
            if unit["unit"] not in priced_units
        ),
    ]
    collection = [
        call["collection_list_usd"] for call in calls if "collection_list_usd" in call
    ]
    models = [call["model_list_usd"] for call in calls if "model_list_usd" in call]
    tokens = {}
    for call in calls:
        counts = call["tokens"]
        if "unit" in call:
            counts = unit_receipt_tokens(counts)
        for kind, count in counts.items():
            if kind == "cache_read":
                kind = "cached_input"
            if kind in TOKEN_KINDS:
                tokens[kind] = tokens.get(kind, 0) + count
    return {
        "currency": "USD",
        "keys": keys,
        "calls": calls,
        "tokens": tokens,
        "collection_list": _amounts(collection),
        "model_list": _amounts(models),
        "total_list": _amounts(collection + models),
        "total_billed": _amounts(
            [call["billed_usd"] for call in calls if "unit" not in call]
        ),
        "unpriced_calls": [
            {"call": index, "components": missing}
            for index, call in enumerate(calls)
            if (
                missing := [
                    kind
                    for kind in ("collection_list_usd", "model_list_usd")
                    if kind in call and call[kind] is None
                ]
            )
        ],
        "pool_cost": pool_cost,
        "pool_spend": _amounts([unit.get("usd") for unit in pool_cost]),
        "zdr_basis": receipt["zdr_basis"],
    }
