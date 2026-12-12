from pathlib import Path

from sew.insight.answers import VERSION as RENDER_VERSION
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
