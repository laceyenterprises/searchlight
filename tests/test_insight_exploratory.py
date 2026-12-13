"""Offline request, response, and receipt checks for optional Insight profiles."""

import json
from dataclasses import replace
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

import pytest
from conftest import KEYS

from sew.insight import answers
from sew.insight.catalog import load_profiles
from sew.insight.run import execute_cell, plan_run, read_json, reconcile_submission, run
from sew.providers import CredentialResolver, HttpResponse

QUESTION = {"id": "Q1", "text": "How does the buffer work?"}
VALUES = {
    "QUERY": QUESTION["text"],
    "RESEARCH_BRIEF": "Explain the buffer and cite its documentation.",
    "SESSION_ID": "session-1",
    "OBJECTIVE": "Find evidence about buffer capacity and maintenance.",
    "KEYWORD_QUERIES": ["buffer capacity", "buffer maintenance"],
    "EXTRACTOR_MODEL": "fixture-model",
}
SOURCE = "https://example.org/capacity"
FIXTURES = Path(__file__).parent / "fixtures" / "insight-answers"
FILTERED_VENDORS = ("brave", "exa", "firecrawl", "parallel", "perplexity", "tavily")
STRUCTURED_VENDORS = ("exa", "parallel", "tavily")


class ScriptedTransport:
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.calls = []

    def request(self, method, url, *, headers, json_body, timeout_seconds):
        self.calls.append((method, url, json_body))
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, HttpResponse) else HttpResponse(200, reply)


def profile(arm):
    return load_profiles([arm])[arm]


def cell(arm, *responses, sleep=lambda _: None, clock=monotonic):
    p = profile(arm) if isinstance(arm, str) else arm
    transport = ScriptedTransport(*responses)
    record = execute_cell(
        p,
        QUESTION,
        values=VALUES,
        transport=transport,
        resolver=CredentialResolver(
            environ={
                **KEYS,
                "SEW_BRAVE_API_KEY": "synthetic-brave",
                "SEW_BRAVE_ANSWERS_API_KEY": "synthetic-brave-answers",
                "SEW_FIRECRAWL_API_KEY": "synthetic-firecrawl",
                "SEW_PERPLEXITY_API_KEY": "synthetic-perplexity",
            }
        ),
        sleep=sleep,
        clock=clock,
    )
    assert record["http_receipt_version"] == "insight-http-v2"
    assert record["version"] == "insight-run-v6"
    assert list(transport.replies) == []
    return record, transport.calls


def test_optional_profiles_are_explicit_gated_and_estimated():
    arms = [
        *(f"{vendor}.search.filtered" for vendor in FILTERED_VENDORS),
        *(f"{vendor}.research.structured" for vendor in STRUCTURED_VENDORS),
        "parallel.search.focused",
        "brave.search.large-context",
        "exa.research.auto",
        "tavily.research.auto",
        "tavily.research.filtered",
    ]
    assert not set(arms) & load_profiles().keys()
    for p in load_profiles(arms).values():
        assert p.raw["optional"] and not p.default_arm
        assert p.raw["terms_gate"]["status"] == "allowed"
        assert p.est_cost_usd > 0 and p.raw["cost_model"]


def test_parallel_focused_extract_targets_ten_unique_pages_and_keeps_diagnostics():
    urls = [f"https://example.org/buffer/{i}" for i in range(10)]
    results = [{"url": url, "excerpts": ["Search excerpt."]} for url in urls]
    results.insert(
        1, {"url": f"{urls[0]}/#duplicate", "excerpts": ["Another excerpt."]}
    )
    failure = {"url": urls[-1], "error": "Page unavailable"}
    record, calls = cell(
        "parallel.search.focused",
        {"results": results, "warnings": ["Search warning"]},
        {
            "results": [{"url": urls[0], "excerpts": ["Focused extract text."]}],
            "errors": [failure],
            "warnings": [{"message": "Extract warning"}],
        },
    )
    assert len(calls) == 2
    search, extract = calls[0][2], calls[1][2]
    assert search["max_chars_total"] == 50000
    assert extract["urls"] == urls and extract["max_chars_total"] == 20000
    assert "advanced_settings" not in extract
    for key in ("objective", "search_queries", "client_model", "session_id"):
        assert extract[key] == search[key]
    assert record["duplicates_merged"] == 1 and record["cost"]["usd"] == 0.015
    assert record["items"][0]["page_text"] == "Focused extract text."
    assert record["items"][-1]["fetch_errors"] == [failure]
    assert record["warnings"] == ["Search warning", {"message": "Extract warning"}]


@pytest.mark.parametrize("vendor", FILTERED_VENDORS)
def test_search_domain_filter_is_symmetric_and_precedes_caps_and_fetches(vendor):
    baseline = profile(f"{vendor}.search")
    filtered = profile(f"{vendor}.search.filtered")
    assert filtered.params == baseline.params
    assert filtered.raw["freshness_overlay"] == baseline.raw["freshness_overlay"]
    assert (
        filtered.raw["source_exclude_domains"]
        == profile("firecrawl.search.filtered").raw["source_exclude_domains"]
    )
    urls = [f"https://example.org/page/{i}" for i in range(10)]
    excluded = [
        "https://video.youtube.com/watch",
        "http://www.video.youtube.com/watch/?utm_source=fixture#duplicate",
        "https://video.youtube.com/other",
    ]
    rows = [
        {"url": url, "text": "Useful evidence.", "excerpts": ["Useful evidence."]}
        for url in [*excluded, *urls]
    ]
    replies = [{"results": rows}]
    if baseline.post_steps:
        replies.append({"results": []})
    record, calls = cell(filtered, *replies)
    assert record["results_excluded_by_domain"] == 2
    assert [row["url"] for row in record["items"]] == urls
    if baseline.post_steps:
        assert calls[1][2]["urls"] == urls[: baseline.post_steps[0]["top_k"]]


@pytest.mark.parametrize(
    ("vendor", "fixture", "answer", "source"),
    [
        ("exa", "exa-rows", "A new buffer holds 32 entries.", SOURCE),
        ("parallel", "parallel-task", "The buffer holds 32 entries.", SOURCE),
        (
            "tavily",
            "tavily-rows",
            "The write queue flushes.",
            "https://example.org/write",
        ),
    ],
)
@pytest.mark.parametrize("serialize", [False, True])
def test_structured_profiles_render_row_citations(
    vendor, fixture, answer, source, serialize
):
    final = json.loads((FIXTURES / f"{fixture}.json").read_text())
    envelope, key = {
        "exa": (final.get("output"), "structured"),
        "parallel": (final.get("output"), "content"),
        "tavily": (final, "content"),
    }[vendor]
    final["status"] = "completed"
    envelope[key]["not_disclosed"] = ["The allocation policy is undisclosed."]
    if serialize:
        envelope[key] = json.dumps(envelope[key])
    replies = [final]
    if vendor == "parallel":
        replies.insert(0, {"run_id": "task-1", "status": "completed"})
    record, calls = cell(f"{vendor}.research.structured", *replies)
    body = calls[0][2]
    if vendor == "exa":
        assert body["query"] == VALUES["RESEARCH_BRIEF"]
        assert body["outputSchema"]["properties"]["findings"]["items"]["required"] == [
            "statement",
            "evidence_url",
        ]
    elif vendor == "parallel":
        assert body["input"] == VALUES["RESEARCH_BRIEF"]
        schema = body["task_spec"]["output_schema"]
        assert (
            schema["type"] == "json"
            and schema["json_schema"]["additionalProperties"] is False
        )
    else:
        assert body["input"] == VALUES["RESEARCH_BRIEF"]
        assert body["output_schema"]["properties"]["findings"]["items"]["required"] == [
            "claim",
            "source_url",
        ]
    rendered = answers.render(record)
    assert "The allocation policy is undisclosed." in rendered.answer_text
    index = next(i for i, row in enumerate(rendered.sources, 1) if row["url"] == source)
    assert f"{answer} [{index}]" in rendered.answer_text
    assert record["status"] == "ok"
    assert record["response"] == final
    assert record["structured_output"] == {
        "version": "structured-research-v1",
        "format": "structured",
    }


@pytest.mark.parametrize(
    ("vendor", "final", "reason"),
    [
        (
            "exa",
            {
                "output": {
                    "structured": "{broken json",
                    "text": f"[Source]({SOURCE}) confirms the capacity.",
                }
            },
            "invalid_json",
        ),
        (
            "parallel",
            {
                "output": {
                    "type": "text",
                    "content": "[1] The source confirms the capacity.",
                    "basis": [{"field": "output", "citations": [{"url": SOURCE}]}],
                }
            },
            "text_output",
        ),
        (
            "tavily",
            {
                "content": {"findings": "invalid"},
                "answer": "[Note] The source confirms the capacity. [1]",
                "sources": [{"url": SOURCE}],
            },
            "invalid_schema",
        ),
        (
            "tavily",
            {
                "content": "[1] The source confirms the capacity.",
                "sources": [{"url": SOURCE}],
            },
            "text_output",
        ),
    ],
)
def test_unparseable_structured_output_records_reason_and_uses_prose(
    vendor, final, reason
):
    final = {"status": "completed", **final}
    replies = [final]
    if vendor == "parallel":
        replies.insert(0, {"run_id": "task-1", "status": "completed"})
    record, _ = cell(f"{vendor}.research.structured", *replies)
    rendered = answers.render(record)
    assert record["status"] == "ok"
    assert "confirms the capacity." in rendered.answer_text
    assert rendered.sources[0]["url"] == SOURCE
    assert record["structured_output"] == {
        "version": "structured-research-v1",
        "format": "text",
        "reason": reason,
    }


def test_timed_out_structured_cell_keeps_fallback_receipt():
    ticks = iter((0, 1200, 1200))
    record, _ = cell(
        "tavily.research.structured",
        {
            "request_id": "task-1",
            "status": "pending",
            "content": "{unfinished",
            "answer": "Partial answer. [1]",
            "sources": [{"url": SOURCE}],
        },
        clock=lambda: next(ticks),
    )
    assert record["status"] == "timeout"
    assert record["error_class"] == "poll_timeout"
    assert record["structured_output"] == {
        "version": "structured-research-v1",
        "format": "text",
        "reason": "invalid_json",
    }
    rendered = answers.render(record)
    assert rendered.answer_text == "Partial answer. [1]"
    assert rendered.sources[0]["url"] == SOURCE


@pytest.mark.parametrize(
    ("receipt", "expected_basis", "expected_usd"),
    [
        pytest.param({"costDollars": {"total": 0.71}}, "measured", 0.71, id="receipt"),
        pytest.param({}, "estimate", 1.0, id="missing-receipt"),
    ],
)
def test_exa_metered_auto_prices_receipt_or_reserved_cap(
    receipt, expected_basis, expected_usd
):
    record, calls = cell(
        "exa.research.auto",
        {"id": "agent-1", "status": "running"},
        {
            "status": "completed",
            "stopReason": "cost_limit_reached",
            "output": {"text": "The buffer holds 32 entries."},
            **receipt,
        },
    )
    assert calls[0][2]["effort"] == "auto"
    assert calls[0][2]["budget"] == {"maxCostDollars": 1}
    assert calls[1][:2] == ("GET", "https://api.exa.ai/agent/runs/agent-1")
    assert record["cost"]["basis"] == expected_basis
    assert record["cost"]["usd"] == expected_usd
    assert record["vendor_stop"] == {
        "reason": "cost_limit_reached",
        "status": "completed",
    }


def test_exa_metered_auto_stops_at_timeout_and_keeps_partial_output():
    ticks = iter((0, 1800, 1800))
    record, calls = cell(
        "exa.research.auto",
        {"id": "agent-1", "status": "running"},
        {},
        {
            "status": "stopped",
            "output": {"text": "Partial buffer evidence."},
            "costDollars": {"total": 0.43},
        },
        clock=lambda: next(ticks),
    )
    url = "https://api.exa.ai/agent/runs/agent-1"
    assert [call[:2] for call in calls[1:]] == [("POST", url + "/stop"), ("GET", url)]
    assert record["stopped_at_timeout"] and record["status"] == "ok"
    assert answers.render(record).answer_text == "Partial buffer evidence."
    assert record["cost"]["usd"] == 0.43


def test_exa_stop_get_has_one_attempt_and_requires_terminal_status():
    arm = profile("exa.research.auto")
    _, stop_url = arm.poll["stop"]
    arm = replace(arm, poll={**arm.poll, "stop": ("GET", stop_url)})
    ticks = iter((0, 1800, 1800))
    record, calls = cell(
        arm,
        {"id": "agent-1", "status": "running"},
        HttpResponse(504, {"warning": "Stop response lost"}),
        {"status": "running"},
        clock=lambda: next(ticks),
    )
    url = "https://api.exa.ai/agent/runs/agent-1"
    assert [call[:2] for call in calls[1:]] == [("GET", url + "/stop"), ("GET", url)]
    assert record["error_class"] == "poll_timeout"
    assert record["uncertain_submission"] and not record["stopped_at_timeout"]
    assert record["warnings"] == ["Stop response lost"]


@pytest.mark.parametrize("variant", ["auto", "filtered"])
def test_tavily_research_variants(variant):
    record, calls = cell(
        f"tavily.research.{variant}",
        {"request_id": "task-1", "status": "pending"},
        {
            "status": "completed",
            "content": "The buffer works. [1] More detail. [2]",
            "sources": [{"url": "https://youtube.com/watch"}, {"url": SOURCE}],
            "usage": {"credits": 7},
            "warnings": ["Research warning"],
        },
    )
    body = calls[0][2]
    assert calls[1][1].endswith("/task-1?include_usage=true")
    if variant == "auto":
        assert (body["model"], body["output_length"]) == ("auto", "standard")
        assert "exclude_domains" not in body
    else:
        assert body["model"] == "pro"
        assert body["exclude_domains"] == record["avoid_domains"]
        assert answers.render(record).sources == [{"url": SOURCE, "title": ""}]
    assert record["cost"]["usd"] == 0.056
    assert record["vendor_stop"] == {"status": "completed"}
    assert record["warnings"] == ["Research warning"]


def test_brave_large_context_keeps_common_result_caps():
    record, calls = cell(
        "brave.search.large-context",
        {"grounding": [{"url": SOURCE, "snippets": ["Evidence " * 900]}]},
    )
    body = calls[0][2]
    assert body["maximum_number_of_tokens"] == 32768
    assert body["maximum_number_of_tokens_per_url"] == 8192
    assert body["maximum_number_of_urls"] == 10
    assert record["items"][0]["chars_delivered"] > 6000
    assert len(record["items"][0]["text"]) <= 6000
    assert record["cost"]["usd"] == 0.005


def test_paid_get_search_keeps_warning_and_does_not_retry():
    sleeps = []
    record, calls = cell(
        replace(profile("brave.search.large-context"), method="GET"),
        HttpResponse(408, {"warning": "Request deadline"}),
        sleep=sleeps.append,
    )
    assert len(calls) == 1 and calls[0][0] == "GET" and calls[0][2] is None
    assert record["uncertain_submission"] and not record["retries"] and not sleeps
    assert record["warnings"] == ["Request deadline"]


@pytest.mark.parametrize(
    ("arm", "prefix", "requests"),
    [
        ("exa.research.auto", (), [("POST", "/agent/runs")]),
        (
            "parallel.search.focused",
            ({"results": [{"url": SOURCE, "excerpts": ["Search evidence."]}]},),
            [("POST", "/v1/search"), ("POST", "/v1/extract")],
        ),
        (
            "parallel.research.structured",
            (
                {"run_id": "run-1", "status": "queued"},
                {"run_id": "run-1", "status": "completed"},
            ),
            [
                ("POST", "/v1/tasks/runs"),
                ("GET", "/v1/tasks/runs/run-1"),
                ("GET", "/v1/tasks/runs/run-1/result"),
            ],
        ),
    ],
)
def test_optional_profile_halts_until_lost_response_is_reconciled(
    tmp_path, arm, prefix, requests
):
    # A terminal result read can retry for the accepted run. The paid POST
    # must never be repeated, even when the result remains unavailable.
    failure = HttpResponse(404, {}) if requests[-1][0] == "GET" else TimeoutError()
    plan = plan_run(
        "software-factories-2026-11",
        arms=[arm],
        question_ids=["Q01", "Q02"],
        state_root=tmp_path,
        extractor_model="fixture-model",
    )
    run_dir = Path(plan["run_dir"])
    ledger_path = run_dir / "ledger.json"

    class ReservedTransport(ScriptedTransport):
        def request(self, method, url, **kwargs):
            ledger = read_json(ledger_path)
            assert ledger["pending"]["question_id"] == "Q01"
            assert ledger["pending"]["arm_id"] == arm
            assert ledger["pending"]["submitted"] is True
            assert ledger["reserved"][arm] == plan["cells"][0]["est_usd"] > 0
            return super().request(method, url, **kwargs)

    writer = {
        "objective": VALUES["OBJECTIVE"],
        "keyword_queries": ["buffer capacity limits", "buffer maintenance guide"],
        "facets": ["What is the buffer capacity?", "How is the buffer maintained?"],
    }
    transport = ReservedTransport(*prefix, failure)
    result = run(
        plan,
        transport=transport,
        writer=lambda: lambda _: writer,
        resolver=CredentialResolver(environ=KEYS),
        sleep=lambda _: None,
        progress=None,
    )
    assert [
        (method, urlsplit(url).path) for method, url, _ in transport.calls
    ] == requests
    held = result["stopped"]
    assert held == read_json(ledger_path)["unreconciled"]
    assert held["question_id"] == "Q01" and held["arm_id"] == arm
    assert not (run_dir / "cells/Q02").exists()
    record = read_json(run_dir / "cells/Q01" / f"{arm}.json")
    assert record["uncertain_submission"]
    if requests[-1][0] == "GET":
        assert record["async_run_handle"] == "run-1"

    resumed = ScriptedTransport()
    assert run(plan, transport=resumed, progress=None)["stopped"] == held
    assert not resumed.calls
    receipt = reconcile_submission(run_dir, f"Q01/{arm}", 0.01)
    assert receipt["actual_usd"] == 0.01
    assert "unreconciled" not in read_json(ledger_path)


def test_poll_recovers_from_a_522_after_acceptance():
    record, calls = cell(
        "exa.research.auto",
        {"id": "agent-1", "status": "running"},
        HttpResponse(522, {"warning": "CDN connection timed out"}),
        {"status": "completed", "output": {"text": "The buffer holds 32 entries."}},
    )

    assert [method for method, *_ in calls] == ["POST", "GET", "GET"]
    assert record["status"] == "ok"
    assert record["vendor_stop"] == {"status": "completed"}
    assert record["warnings"] == ["CDN connection timed out"]
    assert record["retries"] == [{"request": "poll_status", "attempt": 1, "reason": "http_522"}]


@pytest.mark.parametrize("code", [501, 505])
def test_poll_does_not_retry_terminal_http_errors_and_keeps_their_warnings(code):
    record, calls = cell(
        "exa.research.auto",
        {"id": "agent-1", "status": "running"},
        HttpResponse(code, {"error": {"warning": "Unsupported operation"}}),
    )
    assert [method for method, *_ in calls] == ["POST", "GET"]
    assert record["retries"] == [] and record["error_class"] == f"poll_http_{code}"
    assert record["warnings"] == ["Unsupported operation"]


def test_streaming_brave_keeps_finish_reason_and_progress():
    arm = profile("brave.research")
    arm = replace(
        arm, params={**arm.params, "research_maximum_number_of_iterations": 5}
    )
    frames = [
        {
            "choices": [
                {
                    "delta": {
                        "content": '<progress>{"number_of_iterations": 2}</progress>'
                    }
                }
            ]
        },
        {"choices": [{"delta": {"content": "<answer>Buffer evidence.</answer>"}}]},
        {"choices": [{"finish_reason": "length"}], "warnings": ["Length limit"]},
    ]
    stream = "\n\n".join(f"data: {json.dumps(frame)}" for frame in frames)
    record, _ = cell(arm, stream)
    assert record["status"] == "ok"
    assert record["vendor_stop"] == {
        "reason": "length",
        "iterations": 2,
        "iterations_limit": 5,
    }
    assert record["warnings"] == ["Length limit"]


def test_streaming_brave_uses_the_last_finish_reason_even_when_repeated():
    frames = [{"choices": [{"delta": {"content": "<answer>Evidence.</answer>"}}]}]
    frames.extend(
        {"choices": [{"finish_reason": reason}]}
        for reason in ("tool_calls", "stop", "length", "stop")
    )
    stream = "\n\n".join(f"data: {json.dumps(frame)}" for frame in frames)
    record, _ = cell("brave.research", stream)
    assert record["vendor_stop"] == {
        "reason": "stop",
        "finish_reasons": ["tool_calls", "stop", "length"],
    }


def test_firecrawl_budget_message_and_warning_are_receipted():
    record, _ = cell(
        "firecrawl.research",
        {
            "status": "partial",
            "message": "Credit budget exhausted",
            "creditsUsed": 100,
            "data": "Partial buffer evidence.",
            "metadata": {"warnings": ["Credit limit"]},
        },
    )
    assert record["status"] == "ok"
    assert record["vendor_stop"] == {
        "status": "partial",
        "message": "Credit budget exhausted",
        "reason": "credit_limit_reached",
    }
    assert record["warnings"] == ["Credit limit"]


@pytest.mark.parametrize("failure,reason", [(HttpResponse(503, {}), "http_503"), (TimeoutError(), "timeout")])
def test_poll_records_exhausted_request_retries_separately(failure, reason):
    record, _ = cell(
        "exa.research.auto",
        {"id": "agent-1", "status": "running"},
        *([failure] * 4),
        {"status": "completed", "output": {"text": "The buffer holds 32 entries."}},
    )
    assert record["status"] == "ok"
    assert record["retries"] == [
        *({"request": "poll", "attempt": n, "reason": reason} for n in (2, 3, 4)),
        {"request": "poll_status", "attempt": 1, "reason": reason},
    ]
