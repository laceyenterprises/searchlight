from datetime import date
from pathlib import Path

from sew.insight.answers import VERSION as RENDER_VERSION
from sew.insight.catalog import load_profiles, load_shared, placeholders, request_body
from sew.insight.report import REPORT_VERSION
from sew.insight.run import RUN_VERSION


def test_preregistration_pins_current_method_versions():
    path = (
        Path(__file__).resolve().parents[1]
        / "docs/insight-bench/preregistration-2026-12.md"
    )
    grading = path.read_text(encoding="utf-8").split("## Grading and budgets\n", 1)[1]
    pins = grading.split("\n## ", 1)[0]
    assert {RUN_VERSION, RENDER_VERSION, REPORT_VERSION} <= set(pins.split("`")[1::2])


def test_december_research_brief_renders_verbatim_question_without_length_cap():
    shared = load_shared()
    profile = load_profiles(["exa.research"])["exa.research"]
    question = {"id": "Q01", "text": "How does a synthetic service find records?"}
    values = placeholders(question, profile, shared, date(2026, 12, 12))
    brief = request_body(profile, question, values)["query"]

    assert shared.research_brief.startswith("Research question: {{QUERY}}\n\n")
    assert brief.startswith(f"Research question: {question['text']}\n\n")
    assert "{{QUERY}}" not in brief
    assert "short statement" not in brief.lower()
    assert "short findings" not in brief.lower()
