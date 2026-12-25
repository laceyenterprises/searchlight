import json
from dataclasses import asdict
from datetime import date
from html.parser import HTMLParser
from importlib.resources import files
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

from sew.cost_model import load_price_table, model_cost
from sew.providers import HttpResponse
from sew.rod.deployment import Deployment
from sew.rod.report import HTML_POLICY, render_bundle
from sew.rod.report_cost import (
    call_charge,
    collection_charge,
    cost_receipt,
    harness_charge,
    model_charge,
)
from sew.rod.retention import Receipt
from sew.rod.transport import _probe_price


class Markup(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.elements = []
        self.header = []
        self.in_header = False
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))
        if tag == "thead":
            self.in_header = True

    def handle_endtag(self, tag):
        if tag == "thead":
            self.in_header = False

    def handle_data(self, text):
        if self.in_header:
            self.header.append(text)


@pytest.fixture(scope="module")
def deployment():
    return Deployment()


def sample_report(deployment, kit_id):
    kit = deployment.kits[kit_id]
    fields = {
        key: "2026-01-01" if row["type"] == "date" else "Fixture intake"
        for key, row in kit.intake.items()
    }
    source = 'https://example.org/reference?label="quoted"&n=2'
    unsafe = 'javascript:alert("fixture")'
    script = "<script>alert(1)</script>"
    onerror = '<img src=x onerror="alert(1)">'
    return {
        "schema": "rod-report/v1",
        "title": f"Fixture report {script}",
        "retention": "standard",
        "estimate": {},
        "questions": [
            {
                "id": "q1",
                "question": "How does this work?",
                "setup": "fixture",
                "answer": f"Model text {script} {onerror}",
                "sources": [source, unsafe],
            }
        ],
        "briefs": [
            {
                "id": "q1",
                "question": "How does this work?",
                "strength": "supported",
                "answer": [f"A checked answer. {onerror} [c:k1]"],
                "gaps": [],
                "for_an_expert": [],
                "unanswered_reason": None,
                "citations": {"k1": [source]},
                "sources": [source],
                "conflicts": [],
            }
        ],
        "kit": kit_id,
        "kit_label": kit.document["label"],
        "kit_fields": fields,
        "field_labels": {key: row["label"] for key, row in kit.intake.items()},
        "template": kit.report_template,
        "sources": {
            source: {
                "title": f"Source title {script}",
                "snippet": f"Source snippet {onerror}",
                "capture_status": "captured",
                "domain": "example.org",
                "tier": "preferred",
            },
            unsafe: {
                "title": f"Source title {onerror}",
                "snippet": f"Source snippet {script}",
                "domain": "",
                "tier": "other",
            },
        },
        "grade_card": {
            "diligence_requested": "cited",
            "diligence_reached": "cited",
            "setups": [{"id": "fixture", "status": "completed"}],
            "claims": dict.fromkeys(
                ["extracted", "page_verified", "unsupported", "uncaptured", "uncited"],
                0,
            ),
            "contested_pairs": 0,
            "rubric": None,
            "zdr_basis": {},
            "evidence": {
                "reproducible": True,
                "reason": None,
                "manifest_digest": "sha256:" + "a" * 64,
                "captured_pages": 1,
                "pack_available": False,
            },
        },
        "receipt": {},
        "cost_receipt": cost_receipt(
            {"calls": [], "collection_fees": [], "zdr_basis": {}}, [], keys="host"
        ),
    }


@pytest.mark.parametrize(
    ("kit_id", "sections"),
    [
        ("general", ["Summary", "Findings", "Limitations", "Sources"]),
        ("gtm", ["Summary", "Market context", "Findings", "Limitations", "Sources"]),
        (
            "legal",
            ["Summary", "Primary authorities", "Analysis", "Limitations", "Sources"],
        ),
        (
            "practitioner",
            [
                "Summary",
                "Observed practices",
                "Supporting evidence",
                "Limitations",
                "Sources",
            ],
        ),
        (
            "technical",
            [
                "Summary",
                "Technical findings",
                "Applicability",
                "Limitations",
                "Sources",
            ],
        ),
    ],
)
def test_kit_sections_and_schema(deployment, kit_id, sections):
    report = sample_report(deployment, kit_id)
    bundle = render_bundle(report)
    schema = json.loads(
        files("sew.rod").joinpath("rod-report-v1.schema.json").read_bytes()
    )
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(bundle["json"])
    for format_, heading in (("md", "## {}\n"), ("html", "<h2>{}</h2>")):
        positions = [
            bundle[format_].index(heading.format(section)) for section in sections
        ]
        assert positions == sorted(positions)
        assert "A checked answer." in bundle[format_]
        assert "Model text" in bundle[format_]
        assert "Source snippet" in bundle[format_]
        for value in report["kit_fields"].values():
            assert value in bundle[format_]


def test_legal_notice_is_in_repeating_print_header(deployment):
    report = sample_report(deployment, "legal")
    html = render_bundle(report)["html"]
    assert "thead { display: table-header-group; break-inside: avoid; }" in html
    assert Markup(html).header == [
        "Jurisdiction · Fixture intake",
        "As-of date · 2026-01-01",
        "This report is research, not legal advice.",
    ]


def test_untrusted_html_values_are_text_and_only_http_urls_are_links(deployment):
    report = sample_report(deployment, "general")
    report["kit_label"] = '<form onsubmit="bad()">'
    report["template"] = {
        **report["template"],
        "disclaimers": ['<img src=x onerror="bad()">'],
    }
    for url in ("file:///tmp", "data:text/html,test", "//example.org"):
        report["sources"][url] = {"tier": "other", "domain": ""}
    html = render_bundle(report)["html"]
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;" in html
    assert "&lt;form onsubmit=&quot;bad()&quot;&gt;" in html
    assert "javascript:alert(&quot;fixture&quot;)" in html
    assert "&quot;quoted&quot;&amp;n=2" in html
    tags = Markup(html).elements
    for tag, attrs in tags:
        assert tag not in {"script", "img", "form", "link", "iframe"}
        assert not any(name.startswith("on") for name in attrs)
    links = [attrs for tag, attrs in tags if tag == "a"]
    assert links and all(
        attrs
        == {
            "href": 'https://example.org/reference?label="quoted"&n=2',
            "rel": "noopener noreferrer",
        }
        for attrs in links
    )
    assert (
        "meta",
        {"http-equiv": "Content-Security-Policy", "content": HTML_POLICY},
    ) in tags


def test_standard_run_without_captured_pages_is_not_labelled_reproducible(
    deployment,
):
    report = sample_report(deployment, "general")
    report["grade_card"]["evidence"]["captured_pages"] = 0
    bundle = render_bundle(report)
    for format_ in ("md", "html"):
        assert "Reproducible" not in bundle[format_]
        assert "Evidence · No pages captured · Manifest retained" in bundle[format_]
    report["grade_card"]["evidence"]["captured_pages"] = 2
    assert "Evidence · Reproducible · 2 pages captured" in render_bundle(report)["md"]


def test_answer_headings_lists_and_emphasis_render_from_escaped_text(deployment):
    report = sample_report(deployment, "general")
    report["questions"][0]["answer"] = (
        "## Key points\n"
        "Growth was **12% <b>year</b> over year** and *steady*.\n"
        "* First item\n"
        "  1. Nested <script>x</script>\n"
        "| Region | Share |"
    )
    bundle = render_bundle(report)
    md, html = bundle["md"], bundle["html"]
    assert "\n\n#### Key points\n\n" in md
    assert (
        "Growth was **12% \\<b\\>year\\</b\\> over year** and *steady*.\n"
        "- First item\n"
        "  1. Nested \\<script\\>x\\</script\\>\n"
        "\\| Region \\| Share \\|"
    ) in md
    assert "<h4>Key points</h4>" in html
    assert (
        "<p>Growth was <strong>12% &lt;b&gt;year&lt;/b&gt; over year</strong> and "
        "<em>steady</em>.\n"
        "• First item\n"
        "  1. Nested &lt;script&gt;x&lt;/script&gt;\n"
        "| Region | Share |</p>"
    ) in html


def test_long_snippets_are_excerpted_once_per_source(deployment):
    report = sample_report(deployment, "legal")
    source = next(iter(report["sources"]))
    snippet = "Opening marker. " + "word " * 1200 + "closing marker"
    report["sources"][source]["snippet"] = snippet
    bundle = render_bundle(report)
    for format_ in ("md", "html"):
        assert bundle[format_].count("Opening marker.") == 1
        assert "closing marker" not in bundle[format_]
        assert "word word…" in bundle[format_]
    assert bundle["json"]["sources"][source]["snippet"] == snippet


def test_meter_and_cost_receipt_count_reasoning_once(deployment):
    table = deployment.prices
    on_date = date(2026, 12, 24)
    receipt = Receipt(("xai-grok.research",))
    cost, tokens, writer = model_charge(
        "writer",
        SimpleNamespace(provider="openai", model="gpt-6.2-sol"),
        {
            "usage": {
                "prompt_tokens": 1200,
                "completion_tokens": 450,
                "prompt_tokens_details": {"cached_tokens": 200},
                "completion_tokens_details": {"reasoning_tokens": 150},
            }
        },
        table,
        on_date=on_date,
    )
    receipt.meter(cost, tokens)
    receipt.calls.append(writer)
    setup = deployment.setups["xai-grok.research"]
    tokens, collected = collection_charge(
        call_charge(
            "collection",
            "xai",
            model=setup.profile.params["model"],
            model_call=True,
            collection=True,
        ),
        setup.profile,
        [
            {
                "request": {},
                "response": {
                    "usage": {
                        "input_tokens": 900,
                        "output_tokens": 400,
                        "output_tokens_details": {"reasoning_tokens": 100},
                    }
                },
            }
        ],
        table,
        on_date=on_date,
    )
    receipt.meter(None, tokens)
    receipt.calls.append(collected)
    usage = {
        "input_tokens": 8,
        "output_tokens": 64,
        "output_tokens_details": {"reasoning_tokens": 50},
    }
    usd, counts = _probe_price(
        SimpleNamespace(provider="xai", route="research", model="grok-4.7"),
        {"max_output_tokens": 64},
        table,
        HttpResponse(200, {"usage": usage}),
    )
    # The probe fee is still priced on the provider's inclusive output count.
    assert (
        usd
        == model_cost(
            "grok-4.7",
            {"input": 8, "output": 64, "accounting_source": "estimate"},
            table,
        )["amount_usd"]
    )
    receipt.collection_fees.append(
        {
            "provider": "xai",
            "route": "research",
            "usd": usd,
            "billed_usd": None,
            "reserved_usd": usd,
            "tokens": counts,
        }
    )
    receipt.meter(usd, counts)
    priced = cost_receipt(asdict(receipt), [], keys="host")
    assert priced["tokens"]["output"] == 300 + 300 + 14
    assert priced["tokens"]["reasoning"] == 150 + 100 + 50
    assert receipt.tokens == priced["tokens"]


def test_grok_harness_messages_usage_is_priced_and_metered(deployment):
    table = deployment.prices
    on_date = date(2026, 12, 24)
    usage, entry = harness_charge(
        call_charge("agent", "xai", model="grok-4.6", model_call=True, collection=True),
        {
            "model": "grok-4.6",
            "usage": {
                "input_tokens": 12000,
                "cache_read_input_tokens": 3000,
                "output_tokens": 900,
            },
            "cost": {"usd": 0.0, "basis": "subscription", "credits": 0.0},
            "tool_counts": {},
        },
        table,
        on_date=on_date,
    )
    assert (
        usage
        == entry["tokens"]
        == {
            "input": 12000,
            "cached_input": 3000,
            "output": 900,
        }
    )
    assert (
        entry["model_list_usd"]
        == model_cost(
            "grok-4.6",
            {**usage, "accounting_source": "measured"},
            table,
            on_date=on_date,
        )["amount_usd"]
    )


def test_receipt_prices_reasoning_and_preserves_billed_and_unpriced_calls():
    table = load_price_table()
    on_date = date(2026, 12, 24)
    model = "gpt-6.2-sol"
    usage = {
        "input": 1000,
        "output": 300,
        "reasoning": 150,
        "cached_input": 200,
        "cache_write": 0,
    }
    _, agent = harness_charge(
        call_charge("agent", "openai", model=model, model_call=True, collection=True),
        {
            "usage": usage,
            "cost": {"basis": "measured", "usd": 0.03, "search_proxy_usd": 0.01},
        },
        table,
        on_date=on_date,
    )
    expected = model_cost(
        model,
        {**usage, "accounting_source": "measured", "output": 450},
        table,
        on_date=on_date,
    )["amount_usd"]
    assert agent["model_list_usd"] == expected
    _, _, writer = model_charge(
        "writer",
        SimpleNamespace(provider="openai", model=model),
        {
            "usage": {
                "prompt_tokens": 1200,
                "completion_tokens": 450,
                "prompt_tokens_details": {"cached_tokens": 200},
                "completion_tokens_details": {"reasoning_tokens": 150},
            },
            "total_cost_usd": 0.02,
        },
        table,
        on_date=on_date,
    )
    assert writer["model_list_usd"] == expected
    assert writer["tokens"]["reasoning"] == 150
    base = {"calls": [agent, writer], "collection_fees": [], "zdr_basis": {}}
    priced = cost_receipt(base, [], keys="byok")
    assert priced["total_list"]["usd"] == pytest.approx(0.01 + 2 * expected)
    assert priced["total_billed"]["usd"] == pytest.approx(0.05)
    assert priced["unpriced_calls"] == []
    pool = [
        {
            "unit": "fixture",
            "role": "judge",
            "worker_class": "fixture",
            "usd": 0.07,
            "tokens": {"input": 100, "reasoning": 35, "cache_read": 10},
        }
    ]
    unpriced = call_charge("verification", "openai", model_call=True)
    base["calls"].append(unpriced)
    receipt = cost_receipt(base, pool, keys="host")
    assert receipt["pool_cost"] == pool and receipt["pool_spend"]["usd"] == 0.07
    assert receipt["tokens"]["reasoning"] == 335
    assert receipt["total_list"] == {
        "usd": None,
        "known_usd": pytest.approx(0.01 + 2 * expected),
    }
    assert receipt["total_billed"] == {"usd": None, "known_usd": pytest.approx(0.05)}
    assert receipt["unpriced_calls"] == [
        {"call": index, "components": ["model_list_usd"]} for index in (2, 3)
    ]


def test_collection_tariff_and_provider_bill_remain_distinct(deployment):
    setup = deployment.setups["brave.search"]
    _, entry = collection_charge(
        call_charge("collection", setup.provider, collection=True),
        setup.profile,
        [
            {
                "request": {"path": "/res/v1/web/search"},
                "response": {"total_cost_usd": 0.003},
            }
        ],
        deployment.prices,
        on_date=date(2026, 12, 24),
    )
    assert (
        entry["collection_list_usd"]
        == deployment.prices.vendors["brave"]["usd_per_request"]["search:request"]
    )
    assert entry["billed_usd"] == 0.003


def test_fenced_answer_preserves_code_and_escapes_markup(deployment):
    report = sample_report(deployment, "general")
    report["questions"][0]["answer"] = (
        '```python\n# Load the config\n    return "<tag>"\n```\n## Next ###'
    )
    bundle = render_bundle(report)
    assert (
        "<p>```python\n# Load the config\n    return &quot;&lt;tag&gt;&quot;\n```</p>"
        in bundle["html"]
    )
    assert "<h4>Next</h4>" in bundle["html"]
    assert "    return" in bundle["md"]


def test_long_report_answer_lines_use_bounded_formatting(deployment):
    report = sample_report(deployment, "general")
    long_text = "**a " * 16000
    report["questions"][0]["answer"] = f"# Heading{' ' * 32000}\n{long_text}end"
    html = render_bundle(report)["html"]
    assert "<h4>Heading</h4>" in html
    assert f"<p>{long_text}end</p>" in html


def test_anthropic_cache_writes_are_a_breakdown_in_report_totals(deployment):
    receipt = Receipt(())
    cost, tokens, call = model_charge(
        "writer",
        SimpleNamespace(provider="anthropic", model="claude-opus-4-6"),
        {
            "usage": {
                "input_tokens": 100,
                "output_tokens": 10,
                "cache_creation_input_tokens": 500,
                "cache_creation": {"ephemeral_5m_input_tokens": 500},
            }
        },
        deployment.prices,
        on_date=date(2026, 12, 24),
    )
    receipt.meter(cost, tokens)
    receipt.calls.append(call)
    report = sample_report(deployment, "general")
    report["cost_receipt"] = cost_receipt(asdict(receipt), [], keys="byok")
    assert receipt.tokens == report["cost_receipt"]["tokens"]
    assert call["tokens"]["cache_write_5m"] == 500
    assert "cache write (included in input) 500" in render_bundle(report)["md"]
