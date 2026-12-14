"""Synthetic vendor responses exercised at the rendering and extraction boundaries."""

import json
from pathlib import Path

import pytest

from sew.insight import answers, grade
from sew.insight.catalog import InsightSet
from sew.insight.run import read_json, write_json

FIXTURES = Path(__file__).parent / "fixtures" / "insight-answers"
ENDPOINTS = {
    "parallel.research": "https://api.parallel.ai/v1/tasks/runs",
    "parallel.research.responses": "https://api.parallel.ai/v1/responses",
    "exa.research": "https://api.exa.ai/agent/runs",
    "tavily.research": "https://api.tavily.com/research",
    "perplexity.research": "https://api.perplexity.ai/v1/agent",
    "brave.answers": "https://api.search.brave.com/res/v1/chat/completions",
    "brave.research": "https://api.search.brave.com/res/v1/chat/completions",
    "firecrawl.research": "https://api.firecrawl.dev/v2/agent",
    "claude-native.research": "https://api.anthropic.com/v1/messages",
    "openai.research": "https://api.openai.com/v1/responses",
    "xai-grok.research": "https://api.x.ai/v1/responses",
    "gemini-grounding.research": "https://generativelanguage.googleapis.com/v1beta/models/gemini:generateContent",
    "gemini-grounding.research.interactions": "https://generativelanguage.googleapis.com/v1beta/interactions",
}


def fixture_record(name, arm):
    path = FIXTURES / (name + (".sse" if arm.startswith("brave.") else ".json"))
    text = path.read_text(encoding="utf-8")
    return {
        "arm_id": arm,
        "request": {"url": ENDPOINTS[arm]},
        "response": text if path.suffix == ".sse" else json.loads(text),
    }


@pytest.mark.parametrize(
    "fixture,arm,expected,urls,counts",
    [
        (
            "parallel-task",
            "parallel.research",
            "design: The collector uses a ring buffer [2].\nEvidence [2]: It is a ring buffer.\n\n"
            "findings: The buffer holds 32 entries. [1]\nEvidence [1]: Capacity is 32 entries.\nA restart clears it.",
            ("capacity", "layout"),
            (2, 1),
        ),
        (
            "parallel-responses",
            "parallel.research.responses",
            "First fact [2]. Second fact [1]. End of report.",
            ("second", "first"),
            (2, 1),
        ),
        (
            "exa-agent",
            "exa.research",
            "Read the buffer guide [1]. The queue drains before shutdown.",
            ("buffer",),
            (1, 0),
        ),
        (
            "exa-rows",
            "exa.research",
            "findings:\nA new buffer holds 32 entries. [2]\nThe buffer is flushed nightly. [1]",
            ("maintenance", "capacity"),
            (2, 0),
        ),
        (
            "tavily-research",
            "tavily.research",
            "The queue drains at shutdown[2]. The journal retains state[1].\n\n"
            "An invalid reference and an absent reference.",
            ("journal", "shutdown"),
            (2, 2),
        ),
        (
            "tavily-rows",
            "tavily.research",
            "findings:\nThe read queue drains[2].\nThe write queue flushes. [1]",
            ("write", "read"),
            (2, 0),
        ),
        (
            "perplexity-agent",
            "perplexity.research",
            "The sensor reported eight readings [2].\n\nThe sensor shuts down on error [1]. Final vendor sentence.",
            ("lifecycle", "measurement"),
            (2, 0),
        ),
        (
            "brave-answers",
            "brave.answers",
            "The buffer holds 32 entries. [1] The buffer drains at shutdown.",
            ("capacity",),
            (1, 0),
        ),
        (
            "brave-research",
            "brave.research",
            "The buffer drains.\n\nNo capacity was reported.",
            (),
            (0, 0),
        ),
        (
            "firecrawl-agent",
            "firecrawl.research",
            "findings:\nConversion is asynchronous. [2]\nThe buffer is flushed nightly. [1]",
            ("maintenance", "process"),
            (2, 0),
        ),
        (
            "anthropic-messages",
            "claude-native.research",
            "A new buffer holds 32 entries. [1]\n\nA restart clears it. [2]",
            ("capacity", "lifecycle"),
            (2, 0),
        ),
        (
            "openai-responses",
            "openai.research",
            "Café opens at five [1]. The patio closes at nine [2].",
            ("hours", "patio"),
            (2, 1),
        ),
        (
            "xai-responses",
            "xai-grok.research",
            "A new buffer holds 32 entries [2]. The buffer flushes nightly [1].",
            ("maintenance", "capacity"),
            (2, 0),
        ),
        (
            "gemini-grounding",
            "gemini-grounding.research",
            "Café is open [2]. The patio has shade [1].",
            ("patio", "hours"),
            (2, 1),
        ),
        (
            "gemini-interaction",
            "gemini-grounding.research.interactions",
            "Café has a patio [1].\n\n## Summary\nThe patio has shade.",
            ("patio",),
            (1, 0),
        ),
    ],
)
def test_vendor_renderers(fixture, arm, expected, urls, counts):
    rendered = answers.render(fixture_record(fixture, arm))
    assert rendered.answer_text == expected
    assert [item["url"] for item in rendered.sources] == [
        f"https://example.org/{path}" for path in urls
    ]
    renderer = {
        "exa-rows": "exa-agent",
        "tavily-rows": "tavily-research",
        "brave-research": "brave-answers",
    }
    expected_stats = {
        "renderer": renderer.get(fixture, fixture),
        "chars_in": len(expected),
        "chars_out": len(expected),
        "citations_mapped": counts[0],
        "citations_unmapped": counts[1],
    }
    if not urls:
        expected_stats["uncitable"] = True
    assert rendered.render == expected_stats


def test_numbering_preserves_title_and_date_and_avoids_blocked_domains():
    record = fixture_record("tavily-research", "tavily.research")
    rendered = answers.render(record)
    assert rendered.sources == [
        {"url": "https://example.org/journal", "title": "Journal"},
        {
            "url": "https://example.org/shutdown",
            "title": "Shutdown",
            "published": "2026-11-01",
        },
    ]
    record["avoid_domains"] = ["example.org"]
    rendered = answers.render(record)
    assert rendered.sources == []
    assert rendered.render["uncitable"] is True
    assert rendered.render["citations_unmapped"] == 4
    assert "[" not in rendered.answer_text


def test_legacy_generic_render_uses_decoded_urls_and_legacy_budget():
    content = "See https://example.org/article.\n" + "a" * 40_000
    record = {
        "request": {"url": ENDPOINTS["parallel.research"]},
        "response": {
            "content": content,
            "logo": "https://example.org/logo.svg",
            "warnings": ["skip this"],
        },
    }
    rendered = answers.render(record)
    expected = json.dumps(
        {k: v for k, v in record["response"].items() if k != "warnings"}
    )
    assert rendered.answer_text == expected[:40_000]
    assert rendered.sources == [{"url": "https://example.org/article", "title": ""}]
    assert rendered.render == {
        "renderer": "generic",
        "chars_in": len(expected),
        "chars_out": 40_000,
        "citations_mapped": 0,
        "citations_unmapped": 0,
        "chars_dropped": len(expected) - 40_000,
    }


def test_numbered_research_sources_have_no_legacy_cap():
    record = fixture_record("tavily-research", "tavily.research")
    record["response"]["content"] = "The last page is cited [85]."
    record["response"]["sources"] = [
        {"url": f"https://example.org/page/{i}", "title": f"Page {i}"}
        for i in range(1, 86)
    ]
    rendered = answers.render(record)
    assert rendered.answer_text == record["response"]["content"]
    assert len(rendered.sources) == 85
    assert rendered.sources[84]["url"] == "https://example.org/page/85"


def test_gemini_interactions_legacy_outputs_use_the_report_source_list():
    record = fixture_record(
        "gemini-interaction", "gemini-grounding.research.interactions"
    )
    record["response"] = {
        "status": "completed",
        "outputs": [
            {"type": "thought", "text": "Internal step"},
            {"type": "text", "text": "The report cites its second page [2]."},
        ],
        "citations": [
            {"url": "https://example.org/logo.svg"},
            {"url": "https://example.org/second", "title": "Second"},
        ],
    }
    rendered = answers.render(record)
    assert rendered.answer_text == "The report cites its second page [1]."
    assert rendered.sources == [
        {"url": "https://example.org/second", "title": "Second"}
    ]


def test_budget_cuts_before_the_next_section_and_records_chars_dropped():
    record = fixture_record("tavily-research", "tavily.research")
    first = "## A complete section\n" + "Buffer data. " * 3_000 + "It ends here[1]."
    text = first + "\n\n## A second section\n" + "More buffer data. " * 3_000
    record["response"]["content"] = text
    rendered = answers.render(record)
    assert rendered.answer_text == first
    assert rendered.render["chars_out"] == len(first)
    assert rendered.render["chars_dropped"] == len(text) - len(first)
    assert rendered.render["chars_in"] == len(text)
    assert rendered.sources[0]["url"] == "https://example.org/journal"


def test_parallel_evidence_excerpts_cannot_displace_a_complete_report():
    record = fixture_record("parallel-task", "parallel.research")
    text = "x" * (answers.ANSWER_CHARS - len(" [1]"))
    output = record["response"]["output"]
    output["content"] = text
    output["basis"][0]["field"] = "output"
    rendered = answers.render(record)
    assert rendered.answer_text == text + " [1]"
    assert rendered.render["citations_mapped"] == 1
    assert "chars_dropped" not in rendered.render


def test_stored_perplexity_shape_reaches_the_extractor_after_large_tool_results():
    record = fixture_record("perplexity-agent", "perplexity.research")
    record["response"]["output"][1]["contents"][0]["snippet"] *= 8_000
    stored = json.dumps(record, sort_keys=True)
    assert stored.index("Final vendor sentence.") > 289_000

    def extract(payload):
        assert payload["answer"] == (
            "The sensor reported eight readings [2].\n\nThe sensor shuts down on error [1]. Final vendor sentence."
        )
        assert payload["sources"] == [
            {
                "n": 1,
                "url": "https://example.org/lifecycle",
                "title": "Lifecycle",
                "published": None,
                "text": None,
            },
            {
                "n": 2,
                "url": "https://example.org/measurement",
                "title": "Measurement",
                "published": "2026-11-01",
                "text": None,
            },
        ]
        return {
            "claims": [
                {
                    "text": "The sensor reported eight readings.",
                    "source": "[2]",
                    "quote": "The sensor reported eight readings",
                }
            ]
        }

    assert grade.extract_cell(
        extract, "What did the sensor do?", json.loads(stored)
    ) == [
        {
            "text": "The sensor reported eight readings.",
            "url": "https://example.org/measurement",
            "quote": "The sensor reported eight readings",
            "quote_found": False,
        }
    ]


def test_grade_records_render_metadata_and_refuses_mixed_versions(tmp_path):
    arm = "brave.research"
    question = {"id": "Q1", "text": "How does the buffer behave?"}
    insight_set = InsightSet("example", "Example", "example-hash", "", (question,))
    write_json(
        tmp_path / "manifest.json",
        {
            "set_id": insight_set.set_id,
            "set_sha256": insight_set.sha256,
            "profiles": {arm: {}},
        },
    )
    record = fixture_record("brave-research", arm)
    write_json(
        tmp_path / "cells" / "Q1" / f"{arm}.json",
        {**record, "status": "ok", "question_id": "Q1"},
    )

    def model(payload):
        assert payload["answer"] == "The buffer drains.\n\nNo capacity was reported."
        assert payload["sources"] == []
        return {"claims": [{"text": "The buffer drains.", "source": None}]}

    kwargs = {
        "extractor": lambda: model,
        "judge": lambda: model,
        "insight_set": insight_set,
        "progress": None,
    }
    grade.grade_run(tmp_path, **kwargs)
    metadata_path = tmp_path / "grading" / "grading.json"
    metadata = read_json(metadata_path)
    artifact = read_json(tmp_path / "grading" / "extract" / "Q1" / f"{arm}.json")
    assert metadata["answer_render_version"] == "render-v7"
    assert artifact["render"]["uncitable"] is True
    assert artifact["render"]["citations_mapped"] == 0
    assert grade.grade_run(tmp_path, **kwargs)["model_calls"] == 0
    artifact_path = tmp_path / "grading" / "extract" / "Q1" / f"{arm}.json"
    write_json(artifact_path, {**artifact, "render_sha": "previous renderer output"})
    assert grade.grade_run(tmp_path, **kwargs)["model_calls"] == 1
    assert read_json(artifact_path)["render_sha"] == artifact["render_sha"]
    metadata = read_json(metadata_path)
    metadata.pop("answer_render_version")
    write_json(metadata_path, metadata)
    with pytest.raises(grade.InsightError, match="answer rendering version changed"):
        grade.grade_run(tmp_path, **kwargs)
    assert read_json(metadata_path) == metadata


def test_legacy_search_grade_resumes_without_reextracting(tmp_path):
    arm = "exa.search"
    question = {"id": "Q1", "text": "How does the buffer behave?"}
    insight_set = InsightSet("example", "Example", "example-hash", "", (question,))
    write_json(
        tmp_path / "manifest.json",
        {
            "set_id": insight_set.set_id,
            "set_sha256": insight_set.sha256,
            "profiles": {arm: {}},
        },
    )
    write_json(
        tmp_path / "cells" / "Q1" / f"{arm}.json",
        {
            "arm_id": arm,
            "question_id": "Q1",
            "status": "ok",
            "items": [
                {"url": "https://example.org/buffer", "text": "The buffer drains."}
            ],
        },
    )

    def model(payload):
        assert payload["answer"] is None
        return {"claims": []}

    kwargs = {
        "extractor": lambda: model,
        "judge": lambda: model,
        "insight_set": insight_set,
        "progress": None,
    }
    grade.grade_run(tmp_path, **kwargs)
    metadata_path = tmp_path / "grading" / "grading.json"
    metadata = read_json(metadata_path)
    metadata.pop("answer_render_version")
    write_json(metadata_path, metadata)
    assert grade.grade_run(tmp_path, **kwargs)["model_calls"] == 0


@pytest.mark.parametrize(
    "path",
    [
        "blog/logo-design-trends",
        "pixel-art-guide",
        "org/pixels/issues/3",
        "logos/report",
    ],
)
def test_asset_filter_keeps_article_paths(path):
    url = f"https://example.org/{path}"
    rendered = answers.render(
        {"response": f"Article: {url} Asset: https://example.org/logo.svg"}
    )
    assert [source["url"] for source in rendered.sources] == [url]


@pytest.mark.parametrize("declared", [False, True], ids=["omitted", "empty"])
def test_perplexity_maps_an_idless_result_list_by_position(declared):
    record = fixture_record("perplexity-agent", "perplexity.research")
    if declared:
        record["response"]["citations"] = []
    record["response"]["output"] = [
        {
            "type": "search_results",
            "results": [
                {"url": "https://example.org/first"},
                {"url": "https://example.org/second"},
            ],
        },
        {
            "type": "message",
            "role": "assistant",
            "content": [
                {"type": "output_text", "text": "It happened [web:2]."},
            ],
        },
    ]
    rendered = answers.render(record)
    assert rendered.answer_text == "It happened [2]."
    assert rendered.sources[1]["url"] == "https://example.org/second"


def _agent_record(arm, text, url=None):
    return {
        "arm_id": arm,
        "request": {"url": url or ENDPOINTS[arm]},
        "response": {
            "object": "response",
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {"type": "output_text", "text": text, "annotations": []}
                    ],
                }
            ],
        },
    }


def test_perplexity_agent_maps_inline_links_and_reuses_repeated_urls():
    text = (
        "Jobs retry after a timeout [Retry policy](https://example.org/retry). "
        "The cap is four ([cap](https://example.org/cap)) and retries stop "
        "([again](https://example.org/retry)). A bare [2](https://example.org/cap) link."
    )
    rendered = answers.render(_agent_record("perplexity.research", text))
    assert [s["url"] for s in rendered.sources] == [
        "https://example.org/retry",
        "https://example.org/cap",
    ]
    assert rendered.answer_text == (
        "Jobs retry after a timeout Retry policy [1]. "
        "The cap is four (cap [2]) and retries stop (again [1]). A bare [2] link."
    )
    assert rendered.render["citations_mapped"] == 4
    assert rendered.render["citations_unmapped"] == 0
    assert "uncitable" not in rendered.render
    assert answers.VERSION == "render-v7"


def test_perplexity_agent_link_reuses_a_declared_search_result_number():
    record = _agent_record(
        "perplexity.research",
        "Known [a](https://example.org/known) and new [b](https://example.org/new).",
    )
    record["response"]["search_results"] = [
        {"id": 1, "url": "https://example.org/known", "title": "Known"}
    ]
    rendered = answers.render(record)
    assert [s["url"] for s in rendered.sources] == [
        "https://example.org/known",
        "https://example.org/new",
    ]
    assert rendered.answer_text == "Known a [1] and new b [2]."


@pytest.mark.parametrize(
    "arm",
    [
        "tavily.research",
        "firecrawl.research",
        "openai.research",
        "xai-grok.research",
        "parallel.research.responses",
    ],
)
def test_unannotated_vendor_prose_maps_inline_links(arm):
    text = "Finding [source](https://example.org/page) holds."
    record = _agent_record(arm, text)
    if arm == "tavily.research":
        record["response"] = {"content": text, "sources": []}
    elif arm == "firecrawl.research":
        record["response"] = {"data": text, "sources": []}
    rendered = answers.render(record)
    assert rendered.answer_text == "Finding source [1] holds."
    assert [s["url"] for s in rendered.sources] == ["https://example.org/page"]
    assert rendered.render["citations_mapped"] == 1


@pytest.mark.parametrize(
    "arm, envelope",
    [
        ("claude-native.research", lambda text: {"content": [{"type": "text", "text": text}]}),
        ("gemini-grounding.research", lambda text: {"candidates": [{"content": {"parts": [{"text": text}]}}]}),
        ("gemini-grounding.research.interactions", lambda text: {"outputs": [{"type": "text", "text": text}]}),
    ],
)
def test_unannotated_anthropic_and_gemini_prose_maps_inline_links(arm, envelope):
    url = "https://example.org/page"
    record = _agent_record(arm, "")
    record["response"] = envelope(f"Finding [source]({url}) holds.")
    rendered = answers.render(record)
    assert rendered.answer_text == "Finding source [1] holds."
    assert [source["url"] for source in rendered.sources] == [url]
    assert rendered.render["citations_mapped"] == 1


def test_parallel_task_inline_links_only_append_unmentioned_basis_citations():
    inline = "https://example.org/inline"
    basis_only = "https://example.org/basis"
    record = _agent_record("parallel.research", "")
    record["response"] = {"output": {
        "content": f"Finding [source]({inline}) holds.",
        "basis": [{"field": "output", "citations": [{"url": inline}, {"url": basis_only}]}],
    }}
    rendered = answers.render(record)
    assert rendered.answer_text == "Finding source [1] holds. [2]"
    assert [source["url"] for source in rendered.sources] == [inline, basis_only]
    assert rendered.render["citations_mapped"] == 2


def test_annotated_response_text_keeps_its_annotation_markers_only():
    text = "Finding [source](https://example.org/page) holds."
    record = _agent_record("openai.research", text)
    block = record["response"]["output"][0]["content"][0]
    block["annotations"] = [
        {
            "type": "url_citation",
            "url": "https://example.org/page",
            "start_index": 0,
            "end_index": len(text),
        }
    ]
    rendered = answers.render(record)
    assert rendered.answer_text == text + " [1]"
    assert rendered.render["citations_mapped"] == 1


def test_anthropic_discards_citations_before_the_final_tool_call():
    record = fixture_record("anthropic-messages", "claude-native.research")
    expected = answers.render(record)
    record["response"]["content"].insert(
        3,
        {
            "type": "text",
            "text": "I found preliminary evidence.",
            "citations": [
                {
                    "type": "web_search_result_location",
                    "url": "https://example.org/preliminary",
                },
                {"type": "web_search_result_location", "url": "invalid"},
            ],
        },
    )
    assert answers.render(record) == expected


@pytest.mark.parametrize(
    "trailing_text",
    [[], [{"type": "text", "text": " "}]],
    ids=["no-text", "blank-text"],
)
def test_anthropic_preserves_answer_after_trailing_tool_blocks(trailing_text):
    record = fixture_record("anthropic-messages", "claude-native.research")
    expected = answers.render(record)
    record["response"]["content"].extend(
        [
            {"type": "server_tool_use", "name": "web_search"},
            {
                "type": "web_search_tool_result",
                "content": {"type": "web_search_tool_error"},
            },
            *trailing_text,
        ]
    )
    assert answers.render(record) == expected


def test_budget_prefers_a_late_paragraph_over_an_early_heading():
    text = (
        "# Report\n\n## Findings\n"
        + "The buffer retains data during restarts.\n\n" * 2_000
    )
    kept = answers._cut(text)
    assert kept.startswith("# Report\n\n## Findings\nThe buffer")
    assert kept.endswith("during restarts.")
    assert answers.ANSWER_CHARS - 50 <= len(kept) <= answers.ANSWER_CHARS


@pytest.mark.parametrize(
    "endpoint,fixture",
    [
        (
            "v1/projects/example/locations/global/publishers/google/models/gemini:generateContent",
            "gemini-grounding",
        ),
        (
            "v1beta1/projects/example/locations/global/interactions/example-id",
            "gemini-interaction",
        ),
    ],
)
def test_gemini_cloud_uses_the_same_renderers(endpoint, fixture):
    arm = "gemini-grounding.research" + (
        ".interactions" if fixture == "gemini-interaction" else ""
    )
    record = fixture_record(fixture, arm)
    expected = answers.render(record)
    record.update(
        arm_id="gemini.research",
        request={"url": f"https://aiplatform.googleapis.com/{endpoint}"},
    )
    assert answers.render(record) == expected


def test_claude_code_render_uses_result_text_and_excludes_envelope():
    url = "https://example.org/answer"
    rendered = answers.render(
        {
            "arm_id": "claude-native.search",
            "request": {"url": "claude -p"},
            "response": {
                "type": "result",
                "result": f"The answer is 12. {url}",
                "usage": {"input_tokens": 1234},
                "total_cost_usd": 0.11,
            },
        }
    )
    assert rendered.answer_text == f"The answer is 12. {url}"
    assert [source["url"] for source in rendered.sources] == [url]


@pytest.mark.parametrize("suffix", [".", ",", ";", ":"])
def test_cli_bare_citation_preserves_trailing_punctuation(suffix):
    rendered = answers.render({
        "arm_id": "codex-native.research",
        "auth": "subscription",
        "request": {"method": "CLI"},
        "response": f"See https://example.org/page{suffix} Next",
    })
    assert rendered.answer_text == f"See [1]{suffix} Next"
    assert rendered.sources[0]["url"] == "https://example.org/page"


def test_anthropic_joins_adjacent_final_blocks_without_merging_words():
    record = {
        "arm_id": "claude-native.research",
        "response": {"content": [
            {"type": "text", "text": "The count rose in 2025.", "citations": [
                {"type": "web_search_result_location", "url": "https://example.org/page"},
            ]},
            {"type": "text", "text": "Next, it fell."},
        ]},
    }
    assert answers.render(record).answer_text == "The count rose in 2025. [1] Next, it fell."


@pytest.mark.parametrize(
    "first,second",
    [
        ("The company (Acme)", "reported $5B"),
        ("The set {A}", "contains one item"),
        ("Growth hit 15%", "in 2025."),
    ],
)
def test_anthropic_separates_words_after_closing_punctuation(first, second):
    record = {
        "arm_id": "claude-native.research",
        "response": {"content": [
            {"type": "text", "text": first},
            {"type": "text", "text": second, "citations": [
                {"type": "web_search_result_location", "url": "https://example.org/page"},
            ]},
        ]},
    }
    assert answers.render(record).answer_text == f"{first} {second} [1]"


@pytest.mark.parametrize("opening", ['(', '"', '-'])
def test_anthropic_preserves_opening_punctuation_across_blocks(opening):
    record = {
        "arm_id": "claude-native.research",
        "response": {"content": [
            {"type": "text", "text": f"Revenue {opening}"},
            {"type": "text", "text": "about $5B", "citations": [
                {"type": "web_search_result_location", "url": "https://example.org/page"},
            ]},
        ]},
    }
    assert answers.render(record).answer_text == f"Revenue {opening}about $5B [1]"


# --- render-v7: Tavily inline numbers follow the report's own source list ---


def _tavily_record(content, sources):
    record = fixture_record("tavily-research", "tavily.research")
    record["response"] = {"content": content, "sources": sources}
    return record


def _page(n):
    return {"url": f"https://example.org/page/{n}", "title": f"Page {n}"}


ARRAY = [_page(n) for n in (1, 2, 3, 9, 8, 7)]


def test_tavily_list_wins_over_a_differently_ordered_sources_array():
    content = (
        "Fact one [4]. Fact two [5].\n\n## Sources\n\n"
        "[1] https://example.org/list/1\n[2] https://example.org/list/2\n"
        "[3] https://example.org/list/3\n[4] https://example.org/list/4\n"
        "[5] https://example.org/list/5\n"
    )
    rendered = answers.render(_tavily_record(content, ARRAY))
    urls = [source["url"] for source in rendered.sources]
    first, second = rendered.answer_text.split("\n")[0].split(". ")
    assert urls[int(first.split("[")[1].rstrip("].")) - 1] == "https://example.org/list/4"
    assert urls[int(second.split("[")[1].rstrip("].")) - 1] == "https://example.org/list/5"
    # Two inline numbers; the list's own entries are not counted again.
    assert rendered.render["citations_from_list"] == 2
    assert rendered.render["citations_unmapped"] == 0


def test_tavily_without_a_list_falls_back_to_the_array():
    rendered = answers.render(_tavily_record("Fact [4]. Fact [1].", ARRAY))
    assert rendered.answer_text == "Fact [4]. Fact [1]."
    assert rendered.sources[3]["url"] == "https://example.org/page/9"
    assert "citations_from_list" not in rendered.render
    assert rendered.render["citations_mapped"] == 2


@pytest.mark.parametrize(
    "lines",
    [
        ["[1]: https://example.org/list/1", "[2]: https://example.org/list/2"],
        ["[1] <https://example.org/list/1>", "[2] <https://example.org/list/2>"],
        [
            "[1] https://example.org/list/1 - A title",
            "- [2] https://example.org/list/2 (accessed today)",
        ],
        ["[1] [A title](https://example.org/list/1)", "[2]: <https://example.org/list/2>."],
    ],
)
@pytest.mark.parametrize("heading", ["## Sources", "References:", "**Sources**"])
def test_tavily_list_forms_and_headings(lines, heading):
    content = "A [2] and B [1].\n\n" + heading + "\n\n" + "\n".join(lines) + "\n"
    rendered = answers.render(_tavily_record(content, ARRAY))
    assert rendered.render["citations_from_list"] == 2
    by_number = {i: s["url"] for i, s in enumerate(rendered.sources, 1)}
    first = rendered.answer_text.split("\n")[0]
    assert first.startswith("A [")
    a = int(first.split("[")[1].split("]")[0])
    b = int(first.split("[")[2].split("]")[0])
    assert by_number[a] == "https://example.org/list/2"
    assert by_number[b] == "https://example.org/list/1"


def test_tavily_number_missing_from_the_list_falls_back_or_is_unmapped():
    content = (
        "Listed [1]. In the array only [3]. Nowhere [40].\n\n## Sources\n\n"
        "[1] https://example.org/list/1\n[2] https://example.org/list/2\n"
    )
    rendered = answers.render(_tavily_record(content, ARRAY))
    by_number = {i: s["url"] for i, s in enumerate(rendered.sources, 1)}
    text = rendered.answer_text.split("\n")[0]
    markers = [int(part.split("]")[0]) for part in text.split("[")[1:]]
    assert len(markers) == 2  # The unmapped marker is dropped.
    assert by_number[markers[0]] == "https://example.org/list/1"
    assert by_number[markers[1]] == "https://example.org/page/3"
    assert rendered.render["citations_from_list"] == 1
    assert rendered.render["citations_unmapped"] == 1


RENDERER_GOLDEN = json.loads(
    (FIXTURES / "renderer-golden.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("fixture", sorted(RENDERER_GOLDEN))
def test_existing_fixture_renders_are_unchanged_byte_for_byte(fixture):
    """Output recorded under render-v6 for every existing renderer fixture."""
    golden = RENDERER_GOLDEN[fixture]
    rendered = answers.render(fixture_record(fixture, golden["arm"]))
    got = {
        "answer_text": rendered.answer_text,
        "sources": rendered.sources,
        "render": rendered.render,
    }
    assert json.dumps(got, sort_keys=True, ensure_ascii=False) == json.dumps(
        {key: golden[key] for key in got}, sort_keys=True, ensure_ascii=False
    )


def test_tavily_crlf_source_list_and_repeated_source_number():
    content = [
        "Fact [4].\r\n\r\n## Sources\r\n\r\n[4] https://example.org/list/4\r\n",
        "References:\n\n[4] https://example.org/ignored\n",
    ]
    rendered = answers.render(_tavily_record(content, ARRAY))
    urls = [source["url"] for source in rendered.sources]
    assert rendered.render["citations_from_list"] == 1
    assert urls[int(rendered.answer_text.split("[")[1].split("]")[0]) - 1] == "https://example.org/list/4"
    assert "https://example.org/ignored" not in urls
