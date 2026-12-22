"""Search evidence delivered by the insight runner, using synthetic responses."""

import json
from dataclasses import replace
from datetime import date

import pytest

from sew.insight.catalog import (
    InsightError,
    InsightSet,
    load_profiles,
    load_shared,
    parse_profile,
    placeholders,
)
from sew.insight.grade import extract_cell
from sew.insight.publish import sanitize_cell
from sew.insight.receipts import is_stub, load_response, read_cell
from sew.insight.report import render, score
from sew.insight.run import (
    RUN_VERSION,
    _answer_status,
    execute_cell,
    items_from,
    plan_run,
    read_json,
    run,
    write_json,
)
from sew.providers import HttpResponse

from conftest import MODULE_ROOT


FROZEN = MODULE_ROOT / "config/insight/profiles@2026-11"
QUESTION = {"id": "Q1", "text": "Which ceramic bearing tests measured load capacity?"}
TODAY = date(2026, 12, 12)
URL = "https://example.test/article"


class Resolver:
    def resolve(self, credential):
        return "test-credential", "fixture"


class Transport:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    def request(self, method, url, *, headers, json_body, timeout_seconds):
        self.calls.append((method, url, headers, json_body))
        return HttpResponse(200, next(self.responses))


def _profile(arm, **overrides):
    profile = load_profiles([arm])[arm]
    return (
        parse_profile({**profile.raw, **overrides}, "fixture") if overrides else profile
    )


def _set():
    return InsightSet(
        "synthetic", "Synthetic", "set-hash", "Engineering evidence", (QUESTION,)
    )


def _cell(profile, transport, *, bench=None):
    values = placeholders(
        QUESTION,
        profile,
        load_shared(),
        TODAY,
        writer={
            "objective": QUESTION["text"],
            "keyword_queries": ["ceramic load tests", "bearing load"],
        },
    )
    return execute_cell(
        profile,
        QUESTION,
        values=values,
        transport=transport,
        resolver=Resolver(),
        sleep=lambda _: None,
        **({"bench": bench} if bench else {}),
    )


def test_frozen_run_reproduces_item_and_page_defaults(tmp_path):
    plan = plan_run(
        _set(),
        arms=["exa.search"],
        profile_dir=FROZEN,
        run_root=tmp_path,
        today=TODAY,
    )
    item = "[Menu](https://example.test/menu)\n" + "item " * 2000
    page = "  " + ("page " * 5000)
    published = "2026-11-10T06:00:00.000Z"
    transport = Transport(
        {"results": [{"url": URL, "text": item, "publishedDate": published}]},
        {"results": [{"url": URL, "text": page}]},
    )
    run(
        plan,
        transport=transport,
        resolver=Resolver(),
        sleep=lambda _: None,
        progress=None,
    )
    run_dir = tmp_path / plan["run_id"]
    manifest = read_json(run_dir / "manifest.json")
    cell = read_json(run_dir / "cells/Q1/exa.search.json")
    assert manifest["bench"] == {"item_chars": 6000, "page_chars": 20000}
    assert cell["version"] == manifest["version"] == "insight-run-v2"
    assert cell["items"] == [
        {
            "url": URL,
            "title": "",
            "published": published,
            "text": item[:6000],
            "chars_delivered": len(item),
            "page_text": page[:20000],
            "page_chars_delivered": len(page),
            "post_step": "fetched",
        }
    ]


def test_run_uses_shared_caps_and_records_the_method(tmp_path):
    profile_dir = tmp_path / "profiles"
    bench = {"item_chars": 45, "page_chars": 60}
    write_json(profile_dir / "_shared.json", {**load_shared().raw, "bench": bench})
    write_json(
        profile_dir / "exa.search.json",
        load_profiles(["exa.search"], directory=FROZEN)["exa.search"].raw,
    )
    plan = plan_run(_set(), profile_dir=profile_dir, run_root=tmp_path, today=TODAY)
    body = (
        "Unrelated background. " * 20 + "\nCeramic bearing load capacity reached 600 N."
    )
    transport = Transport(
        {"results": [{"url": URL, "text": body}]},
        {"results": [{"url": URL, "text": body}]},
    )
    run(
        plan,
        transport=transport,
        resolver=Resolver(),
        sleep=lambda _: None,
        progress=None,
    )
    run_dir = tmp_path / plan["run_id"]
    manifest = read_json(run_dir / "manifest.json")
    cell = read_json(run_dir / "cells/Q1/exa.search.json")
    assert cell["version"] == manifest["version"] == RUN_VERSION
    assert manifest["bench"] == bench
    (item,) = cell["items"]
    assert item["clip"] == item["page_clip"] == "relevance"
    assert item["chars_kept"] <= 45 and item["page_chars_kept"] <= 60


def test_link_labels_survive_cleanup_and_navigation_disappears():
    body = {
        "results": [
            {
                "url": URL,
                "text": (
                    "[Skip to main content](#main)\n[Home](/) | [Log in](/login)\n\n"
                    "See    [test notes](https://example.test/a_(test)) and "
                    "[![load chart](chart.png)](https://example.test/chart).\n"
                    "See [test notes][results] again.\n[results]: https://example.test/a\n"
                    "See [test notes][results] again.\nPrivacy policy"
                ),
            }
        ]
    }
    (item,) = items_from(_profile("exa.search"), body)
    assert item["text"] == "See test notes and load chart.\nSee test notes again."
    assert item["chars_kept"] == len(item["text"]) < item["chars_delivered"]
    assert item["clip"] == "none"


def test_cleaned_evidence_keeps_footnotes_labels_and_literal_markdown():
    literal = (
        "```python\nif loaded:\n    check()\n    check()\n\n"
        "    # [results]: https://example.test/in-code\n```\n"
        "| Test | Load |\n| --- | --- |\n| A | 600 N |\n| A | 600 N |"
    )
    footnote = "[^1]: Smith 2025 measured 600 N load capacity."
    update = "[Update]: Capacity revised to 650 N."
    expected = f"{footnote}\n{update}\n{literal}"
    body = {"results": [{"url": URL, "text": expected + "\n[results]: <results.md>"}]}
    (item,) = items_from(_profile("exa.search"), body)
    assert item["text"] == expected
    assert item["clip"] == "none"


def test_relevance_clipping_ranks_vendor_excerpts_then_query_overlap():
    body = {
        "data": {
            "web": [
                {
                    "url": URL,
                    "description": "The vendor highlighted this passage.",
                    "markdown": "Background detail. " * 15
                    + "\n\nCeramic bearing load capacity reached 600 N.",
                }
            ]
        }
    }
    (item,) = items_from(
        _profile("firecrawl.search"), body, query=QUESTION["text"], limit=88
    )
    assert (
        item["text"]
        == "The vendor highlighted this passage.\nCeramic bearing load capacity reached 600 N.\nBackgr"
    )
    assert item["clip"] == "relevance" and item["chars_kept"] == 88
    body = {"results": [{"url": URL, "text": "First passage.\nSecond passage."}]}
    (item,) = items_from(_profile("exa.search"), body, query="ceramic", limit=13)
    assert item["text"] == "First passage"
    assert item["clip"] == "head"


def test_text_fields_join_vendor_fields_in_configured_order_and_fall_back():
    body = {
        "data": {
            "web": [
                {
                    "url": URL,
                    "description": "Description",
                    "summary": "Summary",
                    "highlights": ["First highlight", "Second highlight"],
                    "chunks": ["Chunk"],
                    "excerpts": ["Excerpt"],
                    "markdown": "Body",
                }
            ]
        }
    }
    (selected,) = items_from(
        _profile(
            "firecrawl.search", text_fields=["description", "highlights", "markdown"]
        ),
        body,
    )
    assert selected["text"].splitlines() == [
        "Description",
        "First highlight",
        "Second highlight",
        "Body",
        "Summary",
        "Excerpt",
        "Chunk",
    ]
    (default,) = items_from(_profile("firecrawl.search", text_fields=[]), body)
    assert default["text"] == "Body"
    (missing,) = items_from(
        _profile("exa.search", text_fields=["missing"]),
        {"results": [{"url": URL, "text": "Body"}]},
    )
    assert missing["text"] == "Body"
    with pytest.raises(InsightError, match="ordered list"):
        _profile("firecrawl.search", text_fields="markdown")


@pytest.mark.parametrize(
    ("arm", "lane"),
    [("firecrawl.search.highlights", "instant"), ("firecrawl.search.ultra", "ultra")],
)
def test_firecrawl_search_keeps_main_web_items(arm, lane):
    web = [
        {
            "url": URL,
            "title": "Ceramic bearings",
            "highlights": ["First finding."],
            "description": "Second finding.",
            "publishedDate": "2026-05-01T00:00:00Z",
        }
    ]
    expected = [
        {
            "url": URL,
            "title": "Ceramic bearings",
            "published": "2026-05-01",
            "text": "Published: 2026-05-01\n\nFirst finding.\nSecond finding.",
            "chars_delivered": 29,
            "chars_kept": 53,
            "clip": "none",
        }
    ]
    profile = _profile(arm)
    for extra in ({}, {"additionalResults": [{"type": "paper", "attachedToUrl": URL}]}):
        body = {"lane": lane, "data": {"web": web, **extra}}
        assert json.dumps(items_from(profile, body)) == json.dumps(expected)
    lane_only = _cell(profile, Transport({"lane": lane, "data": {"web": web}}))
    assert lane_only["firecrawl_search"] == {"lane": lane}
    cell = _cell(profile, Transport({"data": {"web": web}}))
    assert "firecrawl_search" not in cell
    assert cell["additional_results_scored"] is False
    assert sanitize_cell(cell)["additional_results_scored"] is False


def test_firecrawl_search_with_only_additional_results_has_no_items():
    body = {"data": {"additionalResults": [{"type": "paper", "data": {"url": URL}}]}}
    cell = _cell(_profile("firecrawl.search.highlights"), Transport(body))
    assert cell["status"] == "empty"
    assert cell["items"] == []
    assert cell["firecrawl_search"]["additional_results"] == 1


@pytest.mark.parametrize(
    ("arm", "request_lane", "reply_lane"),
    [
        ("firecrawl.search.highlights", None, "instant"),
        ("firecrawl.search.ultra", "ultra", "ultra"),
        ("firecrawl.search.ultra", "ultra", "instant"),
    ],
)
def test_firecrawl_search_facts_and_run_summary(
    tmp_path, monkeypatch, arm, request_lane, reply_lane
):
    monkeypatch.setattr("sew.insight.run.RAW_CHARS", 1)
    questions = (QUESTION, {**QUESTION, "id": "Q2"}, {**QUESTION, "id": "Q3"})
    plan = plan_run(
        replace(_set(), questions=questions), arms=[arm], run_root=tmp_path, today=TODAY
    )
    web = [{"url": URL, "description": "A bearing carried 10 N."}]
    extra = [
        {"type": "company", "url": f"{URL}/extra", "summary": "Unscored result."},
        {"type": "company", "attachedToUrl": URL},
        {"type": "stock"},
        {},
    ]
    body = {"lane": reply_lane, "data": {"web": web, "additionalResults": extra}}
    transport = Transport(
        body,
        {"data": {"web": web, "additionalResults": [extra[0]]}},
        {"lane": reply_lane, "data": {"web": web, "additionalResults": []}},
    )
    options = {"resolver": Resolver(), "sleep": lambda _: None, "progress": None}
    summary = run(plan, transport=transport, **options)
    assert len(transport.calls) == 3
    assert all(call[3].get("lane") == request_lane for call in transport.calls)

    cells = tmp_path / plan["run_id"] / "cells"
    saved = read_cell(cells / "Q1" / f"{arm}.json")
    assert saved["firecrawl_search"] == {
        "lane": reply_lane,
        "additional_results": 4,
        "additional_results_by_type": {"company": 2, "stock": 1},
    }
    assert is_stub(saved["response"])
    assert load_response(saved) == body
    assert saved["items"] == items_from(_profile(arm), {"data": {"web": web}})
    assert saved["additional_results_scored"] is False
    assert read_cell(cells / "Q2" / f"{arm}.json")["firecrawl_search"] == {
        "additional_results": 1,
        "additional_results_by_type": {"company": 1},
    }
    assert read_cell(cells / "Q3" / f"{arm}.json")["firecrawl_search"] == {
        "lane": reply_lane,
        "additional_results": 0,
        "additional_results_by_type": {},
    }
    expected = {
        arm: {
            "cells_with_additional_results": 2,
            "additional_results": 5,
            "cells_by_lane": {reply_lane: 2},
        }
    }
    assert summary["firecrawl_search_by_arm"] == expected
    assert (
        run(plan, transport=Transport(), **options)["firecrawl_search_by_arm"]
        == expected
    )


def test_firecrawl_search_summary_counts_followup_replies_once_per_cell(tmp_path):
    arm = "firecrawl.search.loop2"
    plan = plan_run(_set(), arms=[arm], run_root=tmp_path, today=TODAY)
    run_dir = tmp_path / plan["run_id"]
    write_json(
        run_dir / "query-writer" / "Q1.json",
        {
            "objective": QUESTION["text"],
            "keyword_queries": ["ceramic load tests", "bearing load"],
            "facets": ["ceramic bearings", "load test results"],
        },
    )
    data = {
        "web": [{"url": URL, "description": "A bearing carried 10 N."}],
        "additionalResults": [{"type": "paper"}],
    }
    summary = run(
        plan,
        writer=lambda: pytest.fail("the saved query-writer output should be reused"),
        transport=Transport(
            *(dict(lane=lane, data=data) for lane in ("instant", "instant", "ultra"))
        ),
        resolver=Resolver(),
        sleep=lambda _: None,
        progress=None,
        followup_model=lambda _: (
            {"queries": ["bearing sizes", "test loads"]},
            {"status": "ok"},
        ),
    )
    assert summary["firecrawl_search_by_arm"] == {
        arm: {
            "cells_with_additional_results": 1,
            "additional_results": 3,
            "cells_by_lane": {"instant": 1, "ultra": 1},
        }
    }


@pytest.mark.parametrize("depth", [None, 10])
def test_canonical_duplicates_merge_before_top_k_and_fetch(depth):
    profile = _profile("parallel.search")
    step = {k: v for k, v in profile.post_steps[0].items() if k != "top_k"}
    if depth is not None:
        step["top_k"] = depth
    profile = _profile("parallel.search", post_steps=[step])
    urls = ["http://WWW.Example.test/article/?utm_source=feed&keep=1#detail"]
    urls += [f"https://example.test/{i}" for i in range(1, 11)]
    results = [{"url": url, "excerpts": [f"Finding {i}"]} for i, url in enumerate(urls)]
    results.insert(
        1,
        {
            "url": "https://example.test/article?keep=1&gclid=b",
            "excerpts": ["Other text"],
        },
    )
    results.insert(
        2,
        {"url": "https://example.test/article?keep=2", "excerpts": ["Different page"]},
    )
    transport = Transport(
        {"results": results},
        {
            "results": [
                {
                    "url": "https://example.test/article?keep=1",
                    "full_content": "Fetched page.",
                }
            ]
        },
    )
    cell = _cell(profile, transport)
    assert cell["duplicates_merged"] == 1
    assert len(cell["items"]) == 10
    assert cell["items"][0]["text"] == "Finding 0\nOther text"
    assert cell["items"][0]["page_text"] == "Fetched page."
    assert cell["items"][1]["text"] == "Different page"
    targets = transport.calls[-1][3]["urls"]
    assert (
        targets
        == [urls[0], "https://example.test/article?keep=2", *urls[1:]][: (depth or 3)]
    )


@pytest.mark.parametrize(
    ("arm", "error_field"),
    [
        ("parallel.search", "errors"),
        ("tavily.search", "failed_results"),
    ],
)
def test_vendor_fetch_errors_recorded_on_the_matching_item(arm, error_field):
    failure = {
        "url": "https://www.example.test/article/#error",
        "error": "Page unavailable.",
    }
    transport = Transport(
        {"results": [{"url": URL, "excerpts": ["Result"], "content": "Result"}]},
        {error_field: [failure], "results": []},
    )
    cell = _cell(_profile(arm), transport)
    assert cell["status"] == "ok"
    (item,) = cell["items"]
    assert item["post_step"] == "fetch_failed"
    assert item["fetch_errors"] == [failure]
    assert "page_text" not in item


@pytest.mark.parametrize(
    ("arm", "fields", "date_value"),
    [
        ("exa.search", {"publishedDate": "2026-12-01T23:58:00Z"}, "2026-12-01"),
        ("parallel.search", {"publish_date": "2026-12-01"}, "2026-12-01"),
        (
            "tavily.search",
            {"published_date": "Tue, 1 Dec 2026 22:10:00 GMT"},
            "2026-12-01",
        ),
        ("brave.search", {"page_age": "2026-12-01T04:05:00Z"}, "2026-12-01"),
        (
            "firecrawl.search",
            {
                "metadata": {
                    "publishedTime": "invalid",
                    "article:published_time": "2026-12-01",
                }
            },
            "2026-12-01",
        ),
        (
            "perplexity.search",
            {"date": "2026-12-01", "last_updated": "2026-12-03"},
            "2026-12-01",
        ),
        ("firecrawl.search", {"metadata": {"modifiedTime": "2026-12-01"}}, None),
        ("perplexity.search", {"last_updated": "2026-12-01"}, None),
    ],
)
def test_publication_date_mapping(arm, fields, date_value):
    body = {"results": [{"url": URL, "text": "Sample result.", **fields}]}
    (item,) = items_from(_profile(arm), body)
    assert item["published"] == date_value


@pytest.mark.parametrize(
    "sources",
    [
        {
            "http://www.example.test/article/": {
                "age": ["", "2026-12-01", "", "2026-12-01T01:02:00Z"]
            }
        },
        [{"url": URL, "age": ["", "2026-12-01", "", "2026-12-01T01:02:00Z"]}],
    ],
)
def test_brave_context_dates_reach_extractor_and_count_toward_budget(sources):
    profile = _profile("brave.search")
    transport = Transport(
        {
            "grounding": {
                "generic": [
                    {
                        "url": URL,
                        "snippets": ["Ceramic bearing load capacity reached 600 N."],
                    },
                    {
                        "url": "https://example.test/other",
                        "snippets": ["No date is available."],
                    },
                ]
            },
            "sources": sources,
        }
    )
    cell = _cell(profile, transport, bench={"item_chars": 50, "page_chars": 20000})
    first, second = cell["items"]
    assert first["published"] == "2026-12-01" and second["published"] is None
    assert cell["dated_item_share"] == 0.5
    assert len(first["text"]) == first["chars_kept"] == 50
    seen = []
    extract_cell(
        lambda payload: seen.append(payload) or {"claims": []}, QUESTION["text"], cell
    )
    assert seen[0]["sources"][0]["text"].startswith("Published: 2026-12-01\n\nCeramic")


@pytest.mark.parametrize("max_results", [10, None])
def test_perplexity_overfetches_shared_allowance_and_keeps_ten_nonempty_results(
    max_results,
):
    profile = _profile(
        "perplexity.search",
        params={**_profile("perplexity.search").params, "max_results": max_results},
    )
    results = [{"url": URL, "snippet": " "}]
    results += [
        {"url": f"https://example.test/{i}", "snippet": f"Finding {i}"}
        for i in range(11)
    ]
    results.insert(
        2,
        {"url": "http://example.test/0?utm_source=test", "snippet": "Another finding"},
    )
    transport = Transport({"results": results})
    cell = _cell(profile, transport)
    assert transport.calls[0][3]["max_results"] == 20
    assert [i["url"] for i in cell["items"]] == [
        f"https://example.test/{i}" for i in range(10)
    ]
    assert cell["items"][0]["text"] == "Finding 0\nAnother finding"


def test_perplexity_page_sized_snippet_is_clipped_by_relevance():
    finding = "Ceramic bearing load capacity reached 600 N."
    snippet = "Background. " * 600 + "\n" + finding
    cell = _cell(
        _profile("perplexity.search"),
        Transport({"results": [{"url": URL, "snippet": snippet}]}),
    )
    assert cell["items"][0]["text"].startswith(finding)
    assert cell["items"][0]["clip"] == "relevance"


def _perplexity_context_step():
    return {
        "op": "perplexity_context",
        "endpoint": "POST https://api.perplexity.ai/v1/context",
        "params": {"urls": "{{TOP_K_URLS}}", "formats": ["markdown"]},
    }


def test_perplexity_context_requests_markdown_and_records_result_status():
    other = "https://example.test/other"
    failure = {"type": "blocked", "message": "Blocked."}
    transport = Transport(
        {"results": [{"url": url, "snippet": "Snippet"} for url in (URL, other)]},
        {
            "results": [
                {
                    "url": URL,
                    "markdown": "General background. " * 10
                    + "\nCeramic bearing load capacity reached 600 N.",
                    "status": {"type": "ok"},
                },
                {"url": other, "status": failure},
            ]
        },
    )
    cell = _cell(
        _profile("perplexity.search", post_steps=[_perplexity_context_step()]),
        transport,
        bench={"item_chars": 6000, "page_chars": 45},
    )
    method, url, _, body = transport.calls[-1]
    assert (method, url) == ("POST", "https://api.perplexity.ai/v1/context")
    assert body == {"urls": [URL, other], "formats": ["markdown"]}
    assert cell["items"][0]["page_text"].startswith(
        "Ceramic bearing load capacity reached 600 N."
    )
    assert cell["items"][0]["page_chars_kept"] <= 45
    assert cell["items"][0]["page_clip"] == "relevance"
    assert cell["items"][1]["fetch_errors"] == [failure]


def test_perplexity_context_ignores_non_list_results():
    cell = _cell(
        _profile("perplexity.search", post_steps=[_perplexity_context_step()]),
        Transport({"results": [{"url": URL, "snippet": "Snippet"}]}, {"results": 1}),
    )
    assert cell["items"][0]["post_step"] == "fetch_empty"


def test_distinct_refs_remain_separate_results():
    root = "https://example.test/article"
    urls = [f"{root}?ref=main", f"{root}?ref=v1"]
    items = items_from(
        _profile("parallel.search"),
        {"results": [{"url": url, "excerpts": [url]} for url in urls]},
    )
    assert [item["url"] for item in items] == urls


def _answer_stream(*chunks, separator=" "):
    return "".join(
        f"data:{separator}{json.dumps({'choices': [{'delta': {'content': chunk}}]})}\n\n"
        for chunk in chunks
    )


@pytest.mark.parametrize(
    ("arm", "response", "status"),
    [
        ("firecrawl.search", {"data": {"web": []}}, "empty"),
        (
            "firecrawl.search",
            {"data": {"web": [{"url": URL, "title": "Only a title"}]}},
            "empty",
        ),
        (
            "firecrawl.search",
            {"data": {"web": [{"url": URL, "description": "We cannot access the full text."}]}},
            "ok",
        ),
        ("firecrawl.search", {"refusal": "Request declined"}, "refused"),
        ("brave.research", {"answer": "I cannot answer this question."}, "refused"),
        ("brave.research", {"answer": "Sorry, but I cannot help with this request."}, "refused"),
        (
            "brave.research",
            {"answer": "I cannot provide exact figures, but measured load capacity reached 600 N."},
            "ok",
        ),
        (
            "brave.research",
            {"answer": "We cannot access the full paper; the abstract reports 600 N."},
            "ok",
        ),
        # Ambiguous continuations stay eligible for scoring so evidence after a caveat survives.
        ("brave.research", {"answer": "I cannot answer this question; it is outside my scope."}, "ok"),
        ("brave.research", {"answer": "I'm unable to help with that, but you can try a search engine."}, "ok"),
        (
            "brave.research",
            {"answer": "I cannot provide exact figures. " + "The measured load reached 600 N. " * 6},
            "ok",
        ),
        (
            "brave.research",
            (
                'data: {"choices":[{"delta":{"content":"<thinking>Checking evidence</thinking><answer>"}}]}\n'
                'data: {"choices":[{"delta":{"content":"{\\"answer\\":\\"I cannot answer the question.\\"}</answer>"}}]}\n'
                "data: [DONE]\n"
            ),
            "refused",
        ),
        ("brave.research", {"answer": "Load capacity reached 600 N."}, "ok"),
        (
            "brave.research",
            {"output": {"content": {"load_test": "Capacity reached 600 N."}}},
            "ok",
        ),
        ("brave.research", {"answer": ""}, "empty"),
        (
            "brave.research",
            _answer_stream(
                "I cannot provide exact figures.", "\n\n", "Load reached 600 N."
            ),
            "ok",
        ),
        (
            "brave.research",
            _answer_stream("I cannot", " ", "answer this question."),
            "refused",
        ),
        ("brave.research", _answer_stream("  ", "\n\n"), "empty"),
        ("brave.research", _answer_stream("Load reached 600 N.", separator=""), "ok"),
        (
            "brave.research",
            "\ufeff: keepalive\n\nevent: message\n"
            + _answer_stream("I cannot", " ", "answer this question.", separator=""),
            "refused",
        ),
        ("brave.research", {"answer": {"found": False, "items": []}}, "empty"),
        (
            "brave.research",
            {
                "output": {
                    "content": {
                        "explanation": "I cannot answer.",
                        "answered": False,
                        "status_code": 200,
                    }
                }
            },
            "refused",
        ),
        ("brave.research", {"answer": {"match_count": 0}}, "ok"),
        (
            "brave.research",
            {
                "choices": [
                    {
                        "message": {
                            "content": (
                                "<thinking>Checking</thinking>"
                                '<answer>{"answer":"I cannot answer."}</answer>'
                            )
                        }
                    }
                ]
            },
            "refused",
        ),
        (
            "brave.research",
            'data: {"choices":[{"delta":{"content":"<progress>Done</progress>"}}]}\n',
            "empty",
        ),
    ],
)
def test_content_statuses(arm, response, status):
    cell = _cell(_profile(arm), Transport(response))
    assert cell["status"] == status
    assert cell["error_class"] == (None if status == "ok" else status)
    assert cell["http_status"] == 200


def test_research_answer_schema_fields():
    assert _answer_status({"data": {"summary": "Load reached 600 N."}}) == "ok"
    parts = [
        {"text": "Checking evidence.", "thought": True},
        {"text": "I cannot answer."},
    ]
    assert _answer_status({"candidates": [{"content": {"parts": parts}}]}) == "refused"
    tool_step = {"type": "google_search_result", "content": [{"text": "Tool output"}]}
    model_step = {"type": "model_output", "content": parts}
    image = {"type": "image", "mime_type": "image/png", "data": "eHh4eHh4"}
    assert _answer_status({"steps": [tool_step]}) == "empty"
    assert _answer_status({"steps": [tool_step, model_step]}) == "refused"
    assert _answer_status({"outputs": [*parts, image]}) == "refused"


def test_firecrawl_research_classifies_polled_data():
    transport = Transport(
        {"id": "firecrawl-run-1", "status": "processing"},
        {"status": "completed", "data": {"summary": "Load reached 600 N."}},
    )
    cell = _cell(_profile("firecrawl.research"), transport)
    assert len(transport.calls) == 2
    assert cell["status"] == "ok"
    assert "exchange" not in cell


@pytest.mark.parametrize("provider_credits", [None, 8, 43])
def test_firecrawl_exchange_receipt_and_run_summary(tmp_path, provider_credits, caplog):
    arm = "firecrawl.research.alexandria"
    plan = plan_run(_set(), arms=[arm], run_root=tmp_path, today=TODAY)
    approval_id = "sample-approval"
    exchange = {
        "enabled": True,
        "onTermsRequired": "ask",
        "paidCalls": 2 if provider_credits else 0,
        "creditsUsed": provider_credits,
        "skippedProviders": [
            {
                "provider": "sample-catalog",
                "reason": "terms_required",
                "approvalId": approval_id,
            },
            {"provider": "other-catalog", "reason": {"approvalId": approval_id}},
        ],
        "requiresAction": {
            "type": "accept_terms",
            "approvalId": approval_id,
            "details": "sample-action-details",
        },
    }
    reply = {
        "status": "completed",
        "data": {"findings": [{"claim": "Load reached 600 N.", "source_url": URL}]},
        "creditsUsed": 42,
        "exchange": exchange,
    }
    raw_reply = json.dumps(reply)
    transport = Transport(
        {"id": "sample-job", "status": "processing"},
        {
            "status": "processing",
            "exchange": {"enabled": True, "paidCalls": 1},
        },
        reply,
    )
    options = {"resolver": Resolver(), "sleep": lambda _: None, "progress": None}
    summary = run(plan, transport=transport, **options)
    saved = read_cell(
        tmp_path / plan["run_id"] / "cells" / QUESTION["id"] / f"{arm}.json"
    )
    receipt = {
        **exchange,
        "skippedProviders": [
            {"provider": "sample-catalog", "reason": "terms_required"},
            {"provider": "other-catalog"},
        ],
        "requiresAction": {"type": "accept_terms"},
    }
    if provider_credits is None:
        del receipt["creditsUsed"]
    assert saved["exchange"] == receipt
    assert saved["response"] == json.loads(raw_reply)
    assert approval_id not in json.dumps(
        {k: v for k, v in saved.items() if k != "response"}
    )
    for cell in (saved, {**saved, "exchange": exchange}):
        public = sanitize_cell(cell)
        assert public["exchange"] == receipt
        assert public["response"]["local_only"] is True
        assert approval_id not in json.dumps(public)

    assert saved["cost"]["credits"] == 42
    if provider_credits is not None and provider_credits > 42:
        assert f"reports {provider_credits} provider credits, above the 42 credits booked" in caplog.text
    else:
        assert "credits booked" not in caplog.text
    assert [call[0] for call in transport.calls] == ["POST", "GET", "GET"]
    expected = {
        arm: {
            "paid_calls": exchange["paidCalls"],
            "provider_credits": provider_credits,
            "skipped_providers": {"sample-catalog": 1, "other-catalog": 1},
        }
    }
    assert summary["firecrawl_exchange_by_arm"] == expected
    assert (
        run(plan, transport=Transport(), **options)["firecrawl_exchange_by_arm"]
        == expected
    )


@pytest.mark.parametrize(
    "action_field",
    [{}, {"requiresAction": {"type": 1, "approvalId": "sample-approval"}}],
)
def test_firecrawl_exchange_omits_action_without_a_string_type(action_field):
    exchange = {"enabled": True, **action_field}
    cell = _cell(
        _profile("firecrawl.research.alexandria"),
        Transport(
            {"id": "sample-job", "status": "processing"},
            {"status": "completed", "exchange": exchange},
        ),
    )
    expected = {"enabled": True}
    assert cell["exchange"] == expected
    assert sanitize_cell({**cell, "exchange": exchange})["exchange"] == expected


def test_firecrawl_exchange_rejects_invalid_scalar_fields():
    exchange = {
        "enabled": {"sample": True},
        "paidCalls": 10**400,
        "creditsUsed": "42",
        "onTermsRequired": "a" * 65,
    }
    cell = _cell(
        _profile("firecrawl.research.alexandria"),
        Transport(
            {"id": "sample-job", "status": "processing"},
            {"status": "completed", "exchange": exchange},
        ),
    )
    assert cell["exchange"] == {}
    assert sanitize_cell({**cell, "exchange": exchange})["exchange"] == {}


def test_empty_and_refused_cells_fail_coverage_and_leave_scored_sample(tmp_path):
    options = {
        "arms": ["firecrawl.search", "brave.research"],
        "run_root": tmp_path,
        "today": TODAY,
    }
    plan = plan_run(_set(), **options)

    class CoverageTransport:
        def request(self, method, url, **kwargs):
            if "firecrawl" in url:
                return HttpResponse(200, {"data": {"web": []}})
            return HttpResponse(200, {"answer": "I cannot answer the question."})

    transport = CoverageTransport()
    run(
        plan,
        transport=transport,
        resolver=Resolver(),
        sleep=lambda _: None,
        progress=None,
    )
    run_dir = tmp_path / plan["run_id"]
    write_json(run_dir / "grading/grading.json", {"seed": 2})
    summary = score(run_dir)
    assert all(
        arm["counts"]["cells"] == 1 and arm["counts"]["cells_ok"] == 0
        for arm in summary["arms"]
    )
    assert all(
        metric["weighted_per_question"]["n"] == 0
        for metric in summary["metrics"].values()
    )
    assert any("2 cells did not return ok" in note for note in summary["caveats"])
    (paired,) = summary["paired_tests"]
    assert paired["n_questions"] == 0
    assert paired["coverage_excluded"] == {"firecrawl.search": 1, "brave.research": 1}
    counts = f"{paired['leader']} 1, {paired['other']} 1"
    assert f"({counts})" in render(summary)
    resumed = plan_run(_set(), **options)
    assert all(cell["done"] for cell in resumed["cells"])
    assert resumed["est_usd_total"] == 0
    run(resumed, transport=Transport(), resolver=Resolver(), progress=None)


def test_tavily_session_header_is_rendered_for_search_and_fetch():
    transport = Transport(
        {"results": [{"url": URL, "content": "Summary"}]}, {"results": []}
    )
    cell = _cell(_profile("tavily.search"), transport)
    session = "sl-tavily.search-Q1-2026-12-12"
    assert all(call[2]["X-Session-Id"] == session for call in transport.calls)
    assert all("session_id" not in call[3] for call in transport.calls)
    assert cell["request"]["headers"]["X-Session-Id"] == session
    assert "test-credential" not in str(cell)
    frozen = load_profiles(["tavily.search"], directory=FROZEN)["tavily.search"]
    assert frozen.params["session_id"] == "{{SESSION_ID}}"
    assert "X-Session-Id" not in frozen.headers


@pytest.mark.parametrize(
    "opening", ["```\nstray", "Feature | Result\n--- | ---\nGate | Open"]
)
def test_page_chrome_after_fence_or_table_is_cleaned(opening):
    from sew.insight.run import _passages

    text = f"Intro\n{opening}\n[Home](/) | [Log in](/login)\nSee [docs](https://example.test) now."
    passages = list(_passages(text))
    assert ("See docs now.", False) in passages
    assert all("[Home]" not in line for line, _ in passages)
    if opening.startswith("Feature"):
        assert (opening, True) in passages
