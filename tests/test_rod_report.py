import json
from datetime import date
from html.parser import HTMLParser
from importlib.resources import files
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

from sew.cost_model import load_price_table, model_cost
from sew.rod.deployment import Deployment
from sew.rod.report import HTML_POLICY, render_bundle
from sew.rod.report_cost import (
    call_charge,
    collection_charge,
    cost_receipt,
    harness_charge,
    model_charge,
)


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
