"""Synthetic receipts and transport fixtures for Insight's spend accounting."""

from __future__ import annotations

import errno
import json
import socket
import ssl
import urllib.error
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest
from conftest import KEYS, MODULE_ROOT, Transport, _plan, _run

from sew.cli import main
from sew.cost_model import load_price_table, model_cost
from sew.insight.catalog import InsightError, load_profiles
from sew.insight.cost import grounding_search_count
from sew.insight.run import (
    _cost,
    dry_run_view,
    execute_cell,
    plan_run,
    read_json,
    reconcile_submission,
    reprice,
    run,
    write_json,
)
from sew.providers import CredentialResolver, HttpResponse


def profile(arm):
    return load_profiles([arm])[arm]


@pytest.mark.parametrize(
    ("arm", "response", "usd"),
    [
        (
            "exa.search",
            {"costDollars": {"search": {"neural": 0.007}, "total": 0.007}},
            0.007,
        ),
        ("tavily.research", {"usage": {"credits": 123}}, 0.984),
        ("firecrawl.search", {"creditsUsed": 12}, 0.00996),
        (
            "perplexity.research",
            {"usage": {"cost": {"total_cost": 0.21, "currency": "USD"}}},
            0.21,
        ),
        ("parallel.search", {"usage": [{"count": 1, "name": "sku_search"}]}, 0.005),
        (
            "parallel.search",
            {"usage": [{"count": 1, "name": "sku_search"}], "results": [{}] * 13},
            0.008,
        ),
        (
            "parallel.search",
            {
                "usage": [
                    {"count": 1, "name": "sku_search"},
                    {"count": 3, "name": "sku_extract"},
                ]
            },
            0.008,
        ),
        (
            "parallel.research",
            {
                "run": {"status": "completed", "processor": "pro"},
                "output": {"content": "Answer"},
            },
            0.100,
        ),
        ("parallel.research", {"run": {"status": "failed", "processor": "pro"}}, 0),
        (
            "parallel.research.responses",
            {"status": "completed", "effort_used": "medium", "usage": None},
            0.05,
        ),
    ],
)
def test_measured_vendor_receipts(arm, response, usd):
    cost = _cost(profile(arm), [response], 1)
    assert cost["basis"] == "measured" and cost["usd"] == pytest.approx(usd)
    evidence = cost["usage"][0]["response"]
    for field in ("costDollars", "creditsUsed", "usage", "effort_used"):
        if response.get(field) is not None:
            assert evidence[field] == response[field]


def test_parallel_provided_dollars_win_and_unknown_sku_requires_estimate():
    arm = profile("parallel.search")
    billed = _cost(
        arm, [{"usage": [{"name": "sku_new", "count": 2, "cost_usd": 0.012}]}], 1
    )
    assert billed["basis"] == "measured" and billed["usd"] == 0.012
    unknown = _cost(arm, [{"usage": [{"name": "sku_new", "count": 2}]}], 1)
    assert unknown["basis"] == "estimate" and unknown["usd"] == arm.est_cost_usd


def test_native_usage_prices_cache_and_tool_counts():
    anthropic = _cost(
        profile("claude-native.research"),
        [
            {
                "model": "claude-opus-5-5",
                "usage": {
                    "input_tokens": 1000,
                    "output_tokens": 200,
                    "cache_read_input_tokens": 500,
                    "cache_creation_input_tokens": 200,
                    "cache_creation": {
                        "ephemeral_5m_input_tokens": 100,
                        "ephemeral_1h_input_tokens": 100,
                    },
                    "server_tool_use": {
                        "web_search_requests": 2,
                        "web_fetch_requests": 4,
                    },
                },
            }
        ],
        1,
    )
    assert anthropic["basis"] == "measured"
    assert anthropic["usd"] == pytest.approx(0.004 + 0.004 + 0.0001 + 0.0013 + 0.02)
    assert anthropic["tool_counts"] == {"searches": 2, "fetches": 4}

    openai_arm = replace(profile("claude-native.research"), arm="openai-responses")
    openai = _cost(
        openai_arm,
        [
            {
                "model": "gpt-6.2-sol",
                "usage": {
                    "input_tokens": 1000,
                    "output_tokens": 300,
                    "input_tokens_details": {"cached_tokens": 500},
                    "output_tokens_details": {"reasoning_tokens": 150},
                },
                "output": [
                    {"type": "web_search_call", "action": {"type": "search"}},
                    {"type": "web_search_call", "action": {"type": "open_page"}},
                    {"type": "web_search_call", "action": {"type": "find_in_page"}},
                    {
                        "type": "web_search_call",
                        "action": {"type": "search"},
                        "status": "failed",
                    },
                ],
            }
        ],
        1,
    )
    assert openai["basis"] == "measured"
    assert openai["usd"] == pytest.approx(0.001 + 0.00005 + 0.003 + 0.01)
    assert openai["tool_counts"] == {
        "searches": 1,
        "pages_opened": 1,
        "find_in_page": 1,
    }

    xai = profile("xai-grok.research")
    response = {
        "model": "grok-4.7",
        "usage": {"input_tokens": 1000, "output_tokens": 100},
        "server_side_tool_usage": {"web_search": 2},
    }
    cost = _cost(xai, [response], 1)
    assert cost["basis"] == "measured" and cost["usd"] == pytest.approx(
        0.002 + 0.0006 + 0.01
    )
    assert cost["tool_counts"] == {"searches": 2}
    missing_search_count = {k: v for k, v in response.items() if k != "server_side_tool_usage"}
    assert _cost(xai, [missing_search_count], 1)["basis"] == "estimate"
    response["usage"]["cost_in_usd_ticks"] = 200_000_000
    assert _cost(xai, [response], 1)["usd"] == 0.02


@pytest.mark.parametrize(
    "response",
    [
        {
            "modelVersion": "gemini-4-carbon",
            "usageMetadata": {
                "promptTokenCount": 1000,
                "toolUsePromptTokenCount": 100,
                "cachedContentTokenCount": 500,
                "candidatesTokenCount": 100,
                "thoughtsTokenCount": 200,
            },
            "candidates": [
                {"groundingMetadata": {"webSearchQueries": ["query A", "query B"]}},
                {"groundingMetadata": {"webSearchQueries": ["query A", " ", ""]}},
            ],
        },
        {
            "model": "gemini-4-argon",
            "usage": {
                "total_input_tokens": 400,
                "total_cached_tokens": 500,
                "total_output_tokens": 100,
                "total_thought_tokens": 200,
            },
            "steps": [
                {
                    "type": "google_search_call",
                    "arguments": {"queries": ["query A", "query B"]},
                },
                {
                    "type": "google_search_call",
                    "arguments": {"queries": ["query A", ""]},
                },
            ],
        },
    ],
)
def test_gemini_cost_uses_unique_queries_cache_and_thinking(response):
    cost = _cost(profile("gemini.research.grounding"), [response], 1)
    assert cost["basis"] == "list (queries counted)"
    assert cost["tool_counts"] == {"searches": 2}
    assert cost["price_as_of"] == ("2026-12-11" if "usageMetadata" in response else "2026-12-06")
    input_usd = 0.0024 if "usageMetadata" in response else 0.0016
    assert cost["usd"] == pytest.approx(2 * 0.014 + input_usd + 0.0001 + 0.006)


# Usage blocks returned by the 2026-12 smoke on software-factories Q01.
SMOKE_USAGE = {
    "gemini.search": {
        "total_input_tokens": 3_236,
        "total_cached_tokens": 127_193,
        "total_output_tokens": 3_459,
        "total_thought_tokens": 6_058,
        "total_tool_use_tokens": 166_060,
        "grounding_tool_count": [{"type": "google_search", "count": 8}],
    },
    "gemini.research": {
        "total_input_tokens": 313_073,
        "total_cached_tokens": 15_573,
        "total_output_tokens": 28_488,
        "total_thought_tokens": 29_595,
        "total_tool_use_tokens": 36_294,
        "grounding_tool_count": [{"type": "google_search", "count": 12}],
    },
    "gemini.research.max": {
        "total_input_tokens": 614_996,
        "input_tokens_by_modality": [
            {"modality": "text", "tokens": 593_396},
            {"modality": "image", "tokens": 21_600},
        ],
        "total_cached_tokens": 55_054,
        "total_output_tokens": 22_506,
        "total_thought_tokens": 65_394,
        "total_tool_use_tokens": 194_811,
        "grounding_tool_count": [{"type": "google_search", "count": 59}],
    },
}


def _stable_flash_table():
    # Flash input and output rates change on 2027-01-01. Price on the first rates.
    table = load_price_table()
    flash = {
        k: v for k, v in table.models["gemini-3.8-flash"].items() if k != "effective_rates"
    }
    return replace(table, models={**table.models, "gemini-3.8-flash": flash})


@pytest.mark.parametrize(
    ("steps", "searches", "billed_tool_tokens"),
    [
        (["google_search_call"], 8, 0),
        (["url_context_result"], 0, 166_060),
        (["google_search_call", "url_context_call"], 8, None),
        (["url_context_call"], 8, None),
        (["model_output"], 8, None),
        (None, 8, None),
    ],
)
def test_gemini_search_tool_token_cost_uses_interaction_evidence(steps, searches, billed_tool_tokens):
    response = {
        "status": "completed",
        "usage": {
            **SMOKE_USAGE["gemini.search"],
            "grounding_tool_count": [{"type": "google_search", "count": searches}],
        },
    }
    if steps is not None:
        response["steps"] = [{"type": kind} for kind in steps]
    arm = profile("gemini.search")
    cost = _cost(arm, [response], 1, table=_stable_flash_table())
    assert cost["tool_counts"] == {"searches": searches}
    assert cost["usage"][0]["response"]["usage"] == response["usage"]
    if billed_tool_tokens is None:
        assert cost["basis"] == "estimate"
        known_tokens = 3_236 * 0.75 + 127_193 * 0.075 + (3_459 + 6_058) * 3.75
        assert cost["usd"] == pytest.approx(
            max(arm.est_cost_usd, known_tokens / 1e6 + searches * 0.014)
        )
        return
    tokens = (3_236 + billed_tool_tokens) * 0.75 + 127_193 * 0.075 + (3_459 + 6_058) * 3.75
    assert cost["basis"] == "list (queries counted)"
    assert cost["usd"] == pytest.approx(tokens / 1e6 + searches * 0.014)
    assert cost["price_source"] == "https://aistudio.google.com/docs/pricing"
    assert cost["price_as_of"] == "2026-12-12" and "estimate_reason" not in cost


@pytest.mark.parametrize(
    ("cached", "basis"),
    [(0, "list (queries counted)"), (3_235, "estimate"), (3_236, "estimate"),
     (3_237, "list (queries counted)")],
)
def test_gemini_partial_cache_uses_an_estimate_when_input_buckets_overlap(cached, basis):
    usage = {
        "total_input_tokens": 3_236,
        "total_output_tokens": 0,
        "total_cached_tokens": cached,
        "grounding_tool_count": [],
    }
    arm = profile("gemini.search")
    cost = _cost(arm, [{"usage": usage}], 1, table=_stable_flash_table())
    assert cost["basis"] == basis
    if basis == "estimate":
        assert cost["usd"] == arm.est_cost_usd
    else:
        assert cost["usd"] == pytest.approx((3_236 * 0.75 + cached * 0.075) / 1e6)


@pytest.mark.parametrize(
    ("block", "basis"),
    [
        # Cached tokens exceed the prompt count, so the prompt cannot include them.
        ("gemini.search", "list (queries counted)"),
        # Cache within the prompt count: the recorded usage reads the same under either
        # rule, so the cell keeps its estimate until a billed amount settles it.
        ("gemini.research", "estimate"),
        ("gemini.research.max", "estimate"),
    ],
)
def test_recorded_interactions_blocks_follow_the_documented_cache_assumption(block, basis):
    usage = SMOKE_USAGE[block]
    response = {"usage": usage, "steps": [{"type": "google_search_call"}]}
    cost = _cost(profile("gemini.search"), [response], 1, table=_stable_flash_table())
    assert cost["basis"] == basis
    assert (usage["total_cached_tokens"] > usage["total_input_tokens"]) == (
        basis != "estimate"
    )


@pytest.mark.parametrize(("tool_tokens", "searches"), [(0, 8), (1_000_000, 0)])
def test_gemini_cache_overlap_keeps_known_charges(tool_tokens, searches):
    response = {
        "steps": [{"type": "url_context_result"}] if tool_tokens else [],
        "usage": {
            "total_input_tokens": 3_236,
            "total_output_tokens": 50_000,
            "total_cached_tokens": 3_235,
            "total_tool_use_tokens": tool_tokens,
            "grounding_tool_count": [{"type": "google_search", "count": searches}],
        },
    }
    cost = _cost(profile("gemini.search"), [response], 1, table=_stable_flash_table())
    assert cost["basis"] == "estimate"
    tokens = (1 + tool_tokens) * 0.75 + 3_235 * 0.075 + 50_000 * 3.75
    assert cost["usd"] == pytest.approx(tokens / 1e6 + searches * 0.014)


@pytest.mark.parametrize(
    ("arm", "searches", "estimate"),
    [("gemini.research", 12, 2.0), ("gemini.research.max", 59, 5.0)],
)
def test_gemini_agents_keep_the_estimate_and_say_why(arm, searches, estimate):
    response = {
        "status": "completed",
        "agent": profile(arm).params["agent"],
        "usage": SMOKE_USAGE[arm],
    }
    cost = _cost(profile(arm), [response], 1)
    assert cost["basis"] == "estimate" and cost["usd"] == estimate
    assert f"no published rate for agent {profile(arm).params['agent']}" in cost["estimate_reason"]
    # The vendor's tool count survives the estimate.
    assert cost["tool_counts"] == {"searches": searches}


def test_gemini_search_count_prefers_the_vendor_tool_count():
    base = {"usage": SMOKE_USAGE["gemini.research"], "steps": []}
    assert _cost(profile("gemini.research"), [base], 1)["tool_counts"] == {"searches": 12}
    # A response that lists no queries still reports the vendor's count.
    queries = [{"type": "google_search_call", "arguments": {"queries": ["a", "b"]}}]
    both = {**base, "steps": queries}
    assert _cost(profile("gemini.research"), [both], 1)["tool_counts"] == {"searches": 12}
    # Without the vendor count, the distinct queries are counted as before.
    bare = {"usage": {"total_input_tokens": 10}, "steps": queries}
    assert _cost(profile("gemini.research"), [bare], 1)["tool_counts"] == {"searches": 2}
    mapped = {"usage": {"grounding_tool_count": {"google_search": 4, "google_maps": 9}}}
    assert _cost(profile("gemini.research"), [mapped], 1)["tool_counts"] == {"searches": 4}


@pytest.mark.parametrize(
    ("counter", "expected"),
    [
        ([{"type": "google_search", "count": 12}, None], 12),
        ([None, {"type": "google_search", "count": 12}, "x"], 12),
        ([{"type": "google_search", "count": 12}, {"type": "google_maps", "count": "x"}], 12),
        ([{"type": "google_search", "count": "12"}, None], None),
        ([None], None),
        ([{"type": "google_maps", "count": 1}, None], None),
        ([{"type": "google_maps", "count": 1}], 0),
        ([], 0),
    ],
)
def test_grounding_search_count_ignores_malformed_siblings(counter, expected):
    assert grounding_search_count({"grounding_tool_count": counter}) == expected


@pytest.mark.parametrize(
    ("day", "cached_rate"), [(date(2026, 12, 31), 0.075), (date(2027, 1, 1), 0.15)]
)
def test_flash_price_table_switches_cached_rate(day, cached_rate):
    usage = {"input": 0, "output": 0, "cached_input": 1_000_000, "accounting_source": "response"}
    cost = model_cost("gemini-3.8-flash", usage, load_price_table(), on_date=day)
    assert cost["amount_usd"] == pytest.approx(cached_rate)


@pytest.mark.parametrize(
    "malformed", [{"total_tool_use_tokens": "166060"}, {"total_tool_use_tokens": -1000},
                  {"total_input_tokens": -10}]
)
def test_gemini_mixed_usage_estimate_discards_price_metadata(malformed):
    usage = SMOKE_USAGE["gemini.search"]
    good = {"status": "completed", "usage": usage, "steps": [{"type": "google_search_call"}]}
    bad = {**good, "usage": {**usage, **malformed}}
    cost = _cost(profile("gemini.search"), [good, bad], 2, table=_stable_flash_table())
    assert cost["basis"] == "estimate"
    assert "malformed" in cost["estimate_reason"]
    assert cost["tool_counts"] == {"searches": 16}
    assert "price_source" not in cost and "price_as_of" not in cost


@pytest.mark.parametrize(
    "counter", [[{"type": "google_search", "count": "8"}], {"google_search": -1}, -1]
)
def test_malformed_gemini_search_count_falls_back_to_visible_queries(counter):
    usage = {**SMOKE_USAGE["gemini.search"], "grounding_tool_count": counter}
    no_queries = {"usage": usage, "steps": []}
    arm = profile("gemini.search")
    assert _cost(arm, [no_queries], 1)["basis"] == "estimate"
    queries = [{"type": "google_search_call", "arguments": {"queries": ["a", "b"]}}]
    cost = _cost(arm, [{**no_queries, "steps": queries}], 1)
    assert cost["basis"] == "list (queries counted)"
    assert cost["tool_counts"] == {"searches": 2}


def test_credit_rate_comes_from_price_table_and_free_allowance_uses_list_price():
    arm = profile("firecrawl.research")
    table = load_price_table()
    assert arm.usd_per_credit == table.vendors["firecrawl"]["usd_per_credit"]
    arm = replace(arm, raw={**arm.raw, "cost_model": {"usd_per_credit": 0.999}})
    table = replace(
        table,
        vendors={
            **table.vendors,
            "firecrawl": {
                **table.vendors["firecrawl"],
                "usd_per_credit": 0.001,
                "source": "https://example.com/pricing",
            },
        },
    )
    cost = _cost(arm, [{"creditsUsed": 0, "status": "completed"}], 1, table=table)
    assert cost["basis"] == "list (free allowance used)" and cost["credits"] == 0
    assert (
        cost["credit_usd"] == 0.001
        and cost["credit_usd_source"] == "https://example.com/pricing"
    )
    assert cost["usd"] == arm.params["maxCredits"] * 0.001
    assert _cost(arm, [{"creditsUsed": 25}], 1, table=table)["usd"] == 0.025
    assert (
        _cost(arm, [{"creditsUsed": 0, "status": "failed"}], 1)["basis"] == "measured"
    )
    assert _cost(profile("firecrawl.search"), [{"creditsUsed": 0}], 1)["usd"] == 0


def test_reprice_legacy_without_network_or_writing(tmp_path, monkeypatch, capsys):
    search, research = profile("firecrawl.search"), profile("firecrawl.research")
    variant = profile("firecrawl.search.loop2")
    write_json(
        tmp_path / "manifest.json",
        {
            "run_id": "synthetic",
            "profiles": {p.arm_id: {"profile": p.raw} for p in (search, research, variant)},
        },
    )
    for qid, arm, credits in (
        ("Q1", search, 20),
        ("Q1", research, 300),
        ("Q2", research, 0),
    ):
        write_json(
            tmp_path / "cells" / qid / f"{arm.arm_id}.json",
            {
                "arm_id": arm.arm_id,
                "question_id": qid,
                "status": "ok",
                "response": {"local_only": True},
                "cost": {
                    "usd": credits * 0.005,
                    "basis": "measured",
                    "credits": credits,
                },
            },
        )
    write_json(
        tmp_path / "cells" / "Q1" / f"{variant.arm_id}.json",
        {"arm_id": variant.arm_id, "question_id": "Q1", "status": "error",
         "error_class": "interrupted_submission", "cost": {"usd": 0.118, "basis": "estimate"}},
    )
    write_json(
        tmp_path / "ledger.json",
        {"spent": {search.arm_id: 0.10, research.arm_id: 1.50}},
    )
    files = {p: p.read_bytes() for p in tmp_path.rglob("*.json")}

    def unexpected(*args, **kwargs):
        pytest.fail("reprice opened a network connection")

    monkeypatch.setattr("sew.providers.UrllibTransport.request", unexpected)
    assert main(["insight", "reprice", "--run", str(tmp_path)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["by_arm"][search.arm_id] == {
        "stored_usd": 0.1,
        "usd": pytest.approx(0.0166),
    }
    assert result["by_arm"][research.arm_id]["usd"] == pytest.approx(0.498)
    assert result["by_arm"][variant.arm_id] == {"stored_usd": 0.118, "usd": 0.118}
    assert result["cells"][-1]["cost"]["basis"] == "list (free allowance used)"
    assert result["cells"][-1]["cost"]["list_credits"] == 300
    assert {p: p.read_bytes() for p in tmp_path.rglob("*.json")} == files


def test_profile_cell_cap_prevents_submission(tmp_path):
    plan = _plan(tmp_path, arms=["exa.search"])
    arm = plan["profiles"]["exa.search"]
    plan["profiles"][arm.arm_id] = replace(arm, max_usd_per_question=0.009)
    transport = Transport()
    summary = run(plan, transport=transport, progress=None)
    assert not transport.calls
    assert summary["status_counts"] == {"skipped_cap": 2}


def test_single_cell_can_overshoot_and_stops_new_submissions(tmp_path):
    class Expensive(Transport):
        def request(self, *args, **kwargs):
            self.calls.append(args)
            return HttpResponse(200, {"costDollars": {"total": 0.07}})

    plan = _plan(
        tmp_path, arms=["exa.search", "tavily.search"], max_usd=0.06, arm_max_usd=0.02
    )
    arm = plan["profiles"]["exa.search"]
    plan["profiles"][arm.arm_id] = replace(arm, max_usd_per_question=0.03)
    transport = Expensive()
    summary = run(
        plan,
        transport=transport,
        resolver=CredentialResolver(environ=KEYS),
        sleep=lambda _: None,
        progress=None,
    )
    assert summary["status_counts"] == {"empty": 1, "skipped_cap": 3}
    assert [method for method, _ in transport.calls] == ["POST"]
    cell = read_json(Path(plan["run_dir"]) / "cells/Q1/exa.search.json")
    assert cell["cost"]["overshoot_usd"] == {"run": 0.01, "arm": 0.05, "cell": 0.04}


@pytest.mark.parametrize("arm", ["brave.research", "exa.research"])
@pytest.mark.parametrize("failure", [HttpResponse(503, {}), TimeoutError()])
def test_paid_post_has_one_attempt(arm, failure):
    class Uncertain:
        methods = []

        def request(self, method, *args, **kwargs):
            self.methods.append(method)
            if isinstance(failure, Exception):
                raise failure
            return failure

    transport = Uncertain()
    cell = execute_cell(
        profile(arm),
        {"id": "Q1"},
        values={"RESEARCH_BRIEF": "Test"},
        transport=transport,
        resolver=CredentialResolver(
            environ={
                **KEYS,
                "SEW_BRAVE_ANSWERS_API_KEY": "synthetic-key",
            }
        ),
        sleep=lambda _: pytest.fail("POST retried"),
    )
    assert transport.methods == ["POST"] and cell["retries"] == []
    assert cell["uncertain_submission"] and cell["cost"]["basis"] == "estimate"


def test_async_get_retries_keep_usage_and_warnings_from_poll_and_result():
    responses = iter(
        [
            HttpResponse(
                202,
                {"run_id": "run_1", "status": "queued", "warnings": ["submit warning"]},
            ),
            HttpResponse(503, {}),
            TimeoutError(),
            HttpResponse(
                200,
                {
                    "status": "completed",
                    "processor": "pro",
                    "warnings": ["poll warning"],
                    "usage": [{"name": "sku_task_run", "count": 1, "cost_usd": 0.09}],
                },
            ),
            HttpResponse(
                200,
                {
                    "run": {
                        "status": "completed",
                        "warnings": ["poll warning", "result warning"],
                    },
                    "stopped_reason": "budget_exhausted",
                    "output": {"content": "Partial answer"},
                },
            ),
        ]
    )

    class Polling:
        methods = []

        def request(self, method, *args, **kwargs):
            self.methods.append(method)
            response = next(responses)
            if isinstance(response, Exception):
                raise response
            return response

    transport = Polling()
    cell = execute_cell(
        profile("parallel.research"),
        {"id": "Q1"},
        values={"RESEARCH_BRIEF": "Test"},
        transport=transport,
        resolver=CredentialResolver(environ=KEYS),
        sleep=lambda _: None,
    )
    assert transport.methods == ["POST", "GET", "GET", "GET", "GET"]
    assert cell["retries"] == [
        {"attempt": 2, "reason": "http_503", "request": "poll"},
        {"attempt": 3, "reason": "timeout", "request": "poll"},
    ]
    assert cell["vendor_stop"] == {"reason": "budget_exhausted", "status": "completed"}
    assert cell["warnings"] == ["submit warning", "poll warning", "result warning"]
    assert cell["cost"]["basis"] == "measured" and cell["cost"]["usd"] == 0.09


def test_firecrawl_spend_controls_pass_through_to_requests():
    class Firecrawl:
        bodies = []

        def request(self, method, url, *, json_body, **kwargs):
            self.bodies.append(json_body)
            return HttpResponse(
                200, {"status": "completed", "creditsUsed": 10, "results": []}
            )

    transport = Firecrawl()
    resolver = CredentialResolver(environ={"SEW_FIRECRAWL_API_KEY": "synthetic-key"})
    pdf = [{"type": "pdf", "maxPages": 5}]
    for arm, params in (
        ("firecrawl.research", {"prompt": "{{RESEARCH_BRIEF}}", "maxCredits": 400}),
        ("firecrawl.search", {"query": "{{QUERY}}", "scrapeOptions": {"parsers": pdf}}),
    ):
        execute_cell(
            replace(profile(arm), params=params),
            {"id": "Q1"},
            values={"QUERY": "Test", "RESEARCH_BRIEF": "Test"},
            transport=transport,
            resolver=resolver,
        )
    assert transport.bodies[0]["maxCredits"] == 400
    assert transport.bodies[1]["scrapeOptions"]["parsers"] == pdf


def test_interrupted_paid_post_is_reserved_and_not_sent_again(tmp_path):
    class Interrupted:
        def request(self, method, *args, **kwargs):
            assert method == "POST"
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _run(
            tmp_path, arms=["exa.search"], question_ids=["Q1"], transport=Interrupted()
        )

    transport = Transport()
    plan, result = _run(
        tmp_path, arms=["exa.search"], question_ids=["Q1"], transport=transport
    )
    assert not transport.calls
    path = Path(plan["run_dir"])
    cell = read_json(path / "cells/Q1/exa.search.json")
    assert (
        cell["uncertain_submission"] and cell["error_class"] == "interrupted_submission"
    )
    assert "pending" not in read_json(path / "ledger.json")
    assert result["spent_usd"] == {"exa.search": 0.01}


def test_interrupted_async_cell_keeps_vendor_run_handle(tmp_path):
    class Interrupted:
        def request(self, method, *args, **kwargs):
            if method == "POST":
                return HttpResponse(202, {"run_id": "run_123", "status": "queued"})
            raise KeyboardInterrupt

    options = {"arms": ["parallel.research"], "question_ids": ["Q1"]}
    with pytest.raises(KeyboardInterrupt):
        _run(tmp_path, transport=Interrupted(), **options)

    transport = Transport()
    plan, _ = _run(tmp_path, transport=transport, **options)
    assert not transport.calls
    cell = read_json(Path(plan["run_dir"]) / "cells/Q1/parallel.research.json")
    assert cell["error_class"] == "interrupted_submission"
    assert cell["async_run_handle"] == "run_123"


def test_interrupted_post_429_backoff_releases_reservation(tmp_path):
    class Rejected:
        def request(self, *args, **kwargs):
            return HttpResponse(429, {})

    def interrupt(_seconds):
        raise KeyboardInterrupt

    options = {"arms": ["exa.search"], "question_ids": ["Q1"]}
    plan = _plan(tmp_path, **options)
    with pytest.raises(KeyboardInterrupt):
        run(
            plan,
            transport=Rejected(),
            resolver=CredentialResolver(environ=KEYS),
            sleep=interrupt,
            progress=None,
        )

    transport = Transport()
    _, result = _run(tmp_path, transport=transport, **options)
    assert [url for _, url, _, _ in transport.calls] == [
        "https://api.exa.ai/search",
        "https://api.exa.ai/contents",
    ]
    assert result["spent_usd"] == {"exa.search": 0.015}


@pytest.mark.parametrize(
    ("submission", "expected_status", "expected_handle"),
    [
        ({"status": "completed", "output": {"content": "Done"}}, "ok", None),
        ({"status": "queued", "run_id": "run_123"}, "failed", "run_123"),
    ],
)
def test_async_terminal_cell_preserves_result_or_handle(
    tmp_path, submission, expected_status, expected_handle
):
    class Vendor:
        def request(self, method, *args, **kwargs):
            if method == "POST":
                return HttpResponse(202, submission)
            assert expected_handle is not None
            return HttpResponse(404, {})

    plan, _ = _run(
        tmp_path, arms=["parallel.research"], question_ids=["Q1"], transport=Vendor()
    )
    cell = read_json(Path(plan["run_dir"]) / "cells/Q1/parallel.research.json")
    assert cell["status"] == expected_status
    assert cell.get("async_run_handle") == expected_handle
    if expected_handle is None:
        assert cell["response"] == submission


@pytest.mark.parametrize("failure", [
    urllib.error.URLError(socket.gaierror(socket.EAI_NONAME, "unknown host")),
    ConnectionRefusedError(),
    *(urllib.error.URLError(OSError(code, "offline")) for code in (
        errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN,
    )),
    urllib.error.URLError(ssl.SSLCertVerificationError("certificate verification failed")),
])
def test_definite_connection_failure_is_free_and_retryable(tmp_path, failure):
    class Offline:
        def request(self, *args, **kwargs):
            raise failure

    options = {"arms": ["exa.search"], "question_ids": ["Q1"]}
    plan, _ = _run(tmp_path, transport=Offline(), **options)
    path = Path(plan["run_dir"]) / "cells/Q1/exa.search.json"
    cell = read_json(path)
    assert cell["error_class"] == "pre_send_error" and cell["cost"]["usd"] == 0
    assert not cell.get("uncertain_submission")

    transport = Transport()
    _run(tmp_path, transport=transport, **options)
    assert transport.calls and read_json(path)["status"] == "ok"


def test_request_render_exception_leaves_an_uncharged_cell(tmp_path, monkeypatch):
    def fail_render(*args, **kwargs):
        raise ValueError("cannot render request")

    monkeypatch.setattr("sew.insight.run.request_body", fail_render)
    transport = Transport()
    plan, _ = _run(tmp_path, arms=["exa.search"], question_ids=["Q1"], transport=transport)
    cell = read_json(Path(plan["run_dir"]) / "cells/Q1/exa.search.json")
    assert not transport.calls
    assert cell["error_class"] == "runner_exception:ValueError" and cell["cost"]["usd"] == 0
    assert not cell.get("uncertain_submission")


def test_rate_limited_submission_retries_and_rejected_fetch_is_free():
    class RateLimited:
        def __init__(self):
            self.submissions = 0
            self.fetches = 0

        def request(self, method, url, **kwargs):
            assert method == "POST"
            if url.endswith("/contents"):
                self.fetches += 1
                return HttpResponse(429, {})
            self.submissions += 1
            if self.submissions == 1:
                return HttpResponse(429, {})
            return HttpResponse(200, {
                "costDollars": {"total": 0.007},
                "results": [{"url": "https://example.test/page", "text": "result"}],
            })

    arm = replace(profile("exa.search"), post_steps=({
        "endpoint": "POST https://api.exa.ai/contents",
        "params": {"urls": "{{TOP_K_URLS}}"},
    },))
    transport = RateLimited()
    cell = execute_cell(
        arm, {"id": "Q1"}, values={"QUERY": "test"}, transport=transport,
        resolver=CredentialResolver(environ=KEYS), sleep=lambda _: None,
    )
    assert (transport.submissions, transport.fetches) == (2, 4)
    assert cell["retries"][0] == {"request": "submit", "attempt": 2, "reason": "http_429"}
    assert cell["cost"]["basis"] == "measured" and cell["cost"]["usd"] == 0.007


def test_resume_skips_legacy_paid_post_with_ambiguous_outcome(tmp_path):
    options = {"arms": ["exa.search"], "question_ids": ["Q1"]}
    plan = _plan(tmp_path, **options)
    write_json(
        Path(plan["run_dir"]) / "cells/Q1/exa.search.json",
        {
            "version": "insight-run-v2",
            "status": "timeout",
            "error_class": "http_504",
            "request": {"method": "POST"},
        },
    )
    assert _plan(tmp_path, **options)["cells"][0]["done"]


def test_ambiguous_submit_stops_budget_and_resume_before_other_cells(tmp_path):
    class LostResponse(Transport):
        def request(self, *args, **kwargs):
            self.calls.append(args)
            raise TimeoutError

    options = {"arms": ["exa.search", "tavily.search"]}
    lost = LostResponse()
    plan, result = _run(tmp_path, transport=lost, **options)
    assert len(lost.calls) == 1
    assert result["stopped"]["reason"] == "unreconciled_submission"
    run_dir = Path(plan["run_dir"])
    assert read_json(run_dir / "ledger.json")["spent"] == {"exa.search": 0.01}
    transport = Transport()
    _, result = _run(tmp_path, transport=transport, **options)
    assert not transport.calls and result["stopped"]["question_id"] == "Q1"
    assert (
        main(
            [
                "insight",
                "reconcile",
                "--run",
                str(run_dir),
                "--cell",
                "Q1/exa.search",
                "--actual-usd",
                "0.015",
            ]
        )
        == 0
    )
    _, result = _run(tmp_path, transport=transport, **options)
    assert all(
        not (url.endswith("/search") and body.get("query", "").startswith("How"))
        for _, url, _, body in transport.calls
        if "api.exa.ai" in url
    )
    assert "stopped" not in result
    assert result["spent_usd"]["exa.search"] == 0.03


def test_other_run_cannot_bypass_pending_or_unreconciled_spend(tmp_path):
    class Interrupted(BaseException):
        pass

    class InterruptedResponse:
        def request(self, *args, **kwargs):
            raise Interrupted

    options = {"arms": ["exa.search"], "question_ids": ["Q1"]}
    original = _plan(tmp_path, **options)

    def next_day_plan():
        return plan_run(
            original["set"],
            **options,
            profile_dir=tmp_path / "profiles",
            state_root=tmp_path / "state",
            today=date(2026, 11, 12),
        )

    alternate = next_day_plan()
    assert alternate["run_id"] != original["run_id"]
    with pytest.raises(Interrupted):
        run(
            original,
            transport=InterruptedResponse(),
            resolver=CredentialResolver(environ=KEYS),
            progress=None,
        )
    run_dir = Path(original["run_dir"])
    manifest = (run_dir / "manifest.json").read_bytes()
    assert read_json(run_dir / "ledger.json")["pending"]["submitted"]
    with pytest.raises(InsightError, match=f"--run {original['run_id']}"):
        next_day_plan()
    transport = Transport()
    with pytest.raises(InsightError, match=f"--run {original['run_id']}"):
        run(alternate, transport=transport)
    assert not Path(alternate["run_dir"], "manifest.json").exists()

    recovered = run(original, transport=transport)
    assert recovered["stopped"]["question_id"] == "Q1"
    assert (run_dir / "manifest.json").read_bytes() == manifest
    with pytest.raises(InsightError, match=f"--run {original['run_id']}"):
        next_day_plan()
    assert not transport.calls
    reconcile_submission(run_dir, "Q1/exa.search", 0.01)
    assert next_day_plan()["run_id"] == alternate["run_id"]


def test_baseline_resume_shows_saved_date_and_refuses_later_calls(tmp_path):
    class UnchargedFailure:
        def request(self, *args, **kwargs):
            return HttpResponse(429, {})

    options = {
        "arms": ["brave.search"],
        "question_ids": ["Q01"],
        "baseline_profile_dir": MODULE_ROOT / "config/insight/profiles@2026-11",
        "state_root": tmp_path,
        "run_id": "study",
    }
    original = plan_run(
        "software-factories-2026-11", today=date(2026, 12, 12), **options
    )
    run(
        original,
        transport=UnchargedFailure(),
        resolver=CredentialResolver(environ={"SEW_BRAVE_API_KEY": "fixture-key"}),
        progress=None,
    )
    path = Path(original["run_dir"]) / "manifest.json"
    manifest = path.read_bytes()
    resumed = plan_run(
        "software-factories-2026-11", today=date(2026, 12, 13), **options
    )
    preview = dry_run_view(resumed)
    assert preview["run_date"] == "2026-12-12"
    assert "2026-12-12 UTC" in preview["execution_blocked"]
    transport = Transport()
    with pytest.raises(InsightError, match="limited to 2026-12-12 UTC"):
        run(resumed, transport=transport)
    assert not transport.calls
    assert path.read_bytes() == manifest


def test_ambiguous_post_step_stops_before_the_next_cell(tmp_path):
    class LostFetch(Transport):
        def request(self, method, url, **kwargs):
            if url.endswith("/contents"):
                self.calls.append((method, url))
                raise TimeoutError
            return super().request(method, url, **kwargs)

    transport = LostFetch()
    plan, result = _run(tmp_path, arms=["exa.search"], transport=transport)
    assert len(transport.calls) == 2
    cell = read_json(Path(plan["run_dir"]) / "cells/Q1/exa.search.json")
    assert cell["items"] and cell["uncertain_submission"]
    assert cell["cost"]["billed_calls"] == 2
    assert result["stopped"]["reason"] == "unreconciled_submission"


@pytest.mark.parametrize("arm", ["brave.research", "exa.research"])
def test_rejected_streamed_or_async_submit_is_one_attempt(arm):
    class Rejected:
        def request(self, *args, **kwargs):
            return HttpResponse(429, {})

    cell = execute_cell(
        profile(arm),
        {"id": "Q1"},
        values={"RESEARCH_BRIEF": "Synthetic prompt"},
        transport=Rejected(),
        resolver=CredentialResolver(
            environ={**KEYS, "SEW_BRAVE_ANSWERS_API_KEY": "fixture-key"}
        ),
        sleep=lambda _: pytest.fail("billed submission retried"),
    )
    assert not cell["retries"] and cell["cost"]["usd"] == 0


@pytest.mark.parametrize("server_response", [None, HttpResponse(503, {})])
def test_paid_get_with_ambiguous_response_is_not_retried(server_response):
    class LostResponse:
        def request(self, method, *args, **kwargs):
            assert method == "GET"
            if server_response is not None:
                return server_response
            raise TimeoutError

    cell = execute_cell(
        replace(profile("brave.search"), method="GET"),
        {"id": "Q1"},
        values={"QUERY": "Synthetic prompt"},
        transport=LostResponse(),
        resolver=CredentialResolver(environ={"SEW_BRAVE_API_KEY": "fixture-key"}),
        sleep=lambda _: pytest.fail("billed GET retried"),
    )
    assert cell["uncertain_submission"] and cell["cost"]["usd"] == 0.005


def test_free_allowance_keeps_list_cost_out_of_api_ledger(tmp_path):
    from sew.insight.run import plan_run

    class FreeRun:
        def request(self, *args, **kwargs):
            return HttpResponse(
                200,
                {"status": "completed", "data": "Synthetic finding", "creditsUsed": 0},
            )

    arm = "firecrawl.research.structured"
    plan = plan_run(
        "software-factories-2026-11",
        arms=[arm],
        question_ids=["Q01"],
        state_root=tmp_path,
    )
    result = run(
        plan,
        transport=FreeRun(),
        resolver=CredentialResolver(environ={"SEW_FIRECRAWL_API_KEY": "fixture-key"}),
        progress=None,
    )
    cell = read_json(Path(plan["run_dir"]) / "cells/Q01" / f"{arm}.json")
    assert cell["cost"]["basis"] == "list (free allowance used)"
    assert cell["cost"]["usd"] > 0 and result["spent_usd_total"] == 0


def test_reported_dollars_do_not_discard_receipted_credits():
    cost = _cost(
        profile("tavily.search"),
        [{"usage": {"credits": 2, "cost": {"total_cost": 0.016}}}],
        1,
    )
    assert cost["usd"] == 0.016 and cost["credits"] == 2


def test_zero_estimate_cannot_submit_paid_search(tmp_path):
    _plan(tmp_path, arms=["exa.search"])
    path = tmp_path / "profiles/exa.search.json"
    write_json(path, {**read_json(path), "est_cost_usd_per_question": 0})
    transport = Transport()
    from sew.insight.catalog import InsightError

    with pytest.raises(InsightError, match="positive estimate"):
        _run(tmp_path, arms=["exa.search"], max_usd=0, transport=transport)
    assert not transport.calls


def test_omitting_cap_flags_on_resume_keeps_the_run_budget(tmp_path):
    options = {"arms": ["exa.search"]}
    first, _ = _run(
        tmp_path, question_ids=["Q1"], max_usd=0.02, arm_cap_multiplier=1.3, **options
    )
    manifest_path = Path(first["run_dir"]) / "manifest.json"
    manifest = read_json(manifest_path)
    assert manifest["assignments"] == {"exa.search": ["Q1"]}
    assert manifest["budget"] == {
        "max_usd": 0.02,
        "arm_cap_multiplier": 1.3,
        "arm_max_usd": None,
    }
    transport = Transport()
    _, result = _run(tmp_path, question_ids=["Q2"], transport=transport, **options)
    assert not transport.calls and result["status_counts"] == {"skipped_cap": 1}
    assert result["spent_usd_total"] == 0.015
    resumed = read_json(manifest_path)
    assert resumed["assignments"] == {"exa.search": ["Q1", "Q2"]}
    assert resumed["budget"] == manifest["budget"]


def test_crash_after_cell_write_settles_the_saved_receipt_once(tmp_path):
    def interrupt(_message):
        raise KeyboardInterrupt

    options = {"arms": ["exa.search"], "question_ids": ["Q1"]}
    plan = _plan(tmp_path, **options)
    with pytest.raises(KeyboardInterrupt):
        run(
            plan,
            resolver=CredentialResolver(environ=KEYS),
            transport=Transport(),
            progress=interrupt,
        )
    path = Path(plan["run_dir"])
    assert read_json(path / "ledger.json")["pending"]
    transport = Transport()
    for _ in range(2):
        _, result = _run(tmp_path, transport=transport, **options)
        assert result["spent_usd_total"] == 0.015 and "stopped" not in result
    assert not transport.calls


@pytest.mark.parametrize(("max_usd", "arm_cap"), [(2, 10), (10, 2)])
def test_concurrent_reservations_cannot_overbook_either_cap(tmp_path, max_usd, arm_cap):
    from concurrent.futures import ThreadPoolExecutor
    from sew.insight.run import Ledger

    ledger = Ledger(
        tmp_path / "ledger.json", max_usd=max_usd, arm_caps={"fixture": arm_cap}
    )
    with ThreadPoolExecutor(max_workers=8) as workers:
        assert sum(workers.map(lambda _: ledger.reserve("fixture", 1), range(16))) == 2
    assert ledger.total() == 2


def test_async_stop_must_be_confirmed_before_releasing_submission(tmp_path):
    class StillRunning:
        def request(self, method, url, **kwargs):
            if url.endswith("/stop"):
                return HttpResponse(503, {})
            return HttpResponse(
                200,
                {
                    "id": "run_fixture",
                    "status": "running",
                    "output": {"text": "Synthetic partial result"},
                },
            )

    ticks = iter([0, 1801, 1802])
    cell = execute_cell(
        profile("exa.research.medium"),
        {"id": "Q1"},
        values={"RESEARCH_BRIEF": "Synthetic prompt"},
        transport=StillRunning(),
        resolver=CredentialResolver(environ=KEYS),
        sleep=lambda _: None,
        clock=lambda: next(ticks),
    )
    assert cell["status"] == "timeout" and cell["uncertain_submission"]
    assert cell["async_run_handle"] == "run_fixture"
    assert cell["response"]["output"]["text"] == "Synthetic partial result"


@pytest.mark.parametrize("receipt_date, expected", [("2026-12-31", 4.50), ("2027-01-01", 9.00)])
def test_reprice_uses_effective_rates_on_the_receipt_date(tmp_path, receipt_date, expected):
    arm = profile("gemini.search")
    write_json(tmp_path / "manifest.json", {"run_id": "fixture", "profiles": {arm.arm_id: {"profile": arm.raw}}})
    write_json(tmp_path / "cells" / "Q01" / f"{arm.arm_id}.json", {
        "arm_id": arm.arm_id, "question_id": "Q01", "status": "ok", "date": receipt_date,
        "cost": {"basis": "list (queries counted)", "usd": 0, "billed_calls": 1, "usage": [
            {"request": {}, "response": {"modelVersion": "gemini-3.8-flash", "grounding_query_count": 0,
             "usageMetadata": {"promptTokenCount": 1_000_000, "candidatesTokenCount": 1_000_000}}},
        ]},
    })
    assert reprice(tmp_path)["usd"] == pytest.approx(expected)


def test_missing_sibling_manifest_names_the_run_with_the_hold(tmp_path):
    from sew.insight.run import _check_other_run_holds

    write_json(tmp_path / "copied-run" / "ledger.json", {"pending": {"submitted": True}})
    with pytest.raises(InsightError, match="copied-run.*submission hold.*manifest.json"):
        _check_other_run_holds(tmp_path / "fresh-run", "fixture-set")
