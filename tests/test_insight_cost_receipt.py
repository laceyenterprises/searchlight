"""Receipt arithmetic using saved per-call usage and optional cost."""

from pathlib import Path

import pytest
import yaml

from sew import cli
from sew.cost_model import load_price_table
from sew.insight.cost_receipt import (
    _collection_cell,
    _read_units,
    cost_receipt,
    price_units,
)
from sew.insight.run import read_json, write_json
from sew.live_harness import _claude_usage_row


ROOT = Path(__file__).resolve().parents[1]


def _unit(model, digest, *, role="judge", subscription=True):
    return {
        "role": role,
        "worker_class": "fixture",
        "usage": [
            {
                "model": model,
                "call_digest": digest * 64,
                "tokens_in": 1_000_000,
                "tokens_out": 200_000,
                "tokens_cached": 200_000,
                "tokens_cache_write": 300_000,
                "billing_basis": "subscription" if subscription else "metered-api",
            }
        ],
    }


@pytest.fixture
def fixture(tmp_path):
    run = tmp_path / "study"
    write_json(run / "manifest.json", {})
    price = tmp_path / "prices.yaml"
    rates = {
        "rate_basis": "published_list_price",
        "source": "https://example.com",
        "as_of": "2026-01-01",
    }
    price.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "vendors": {},
                "models": {
                    "production": {
                        **rates,
                        "input_usd_per_mtok": 2,
                        "output_usd_per_mtok": 6,
                        "cached_input_usd_per_mtok": 0.5,
                        "cache_write_usd_per_mtok": 4,
                    },
                    "reference": {
                        **rates,
                        "input_usd_per_mtok": 8,
                        "output_usd_per_mtok": 10,
                        "cache_write_5m_usd_per_mtok": 12,
                        "cache_write_1h_usd_per_mtok": 16,
                    },
                },
            }
        )
    )
    return run, price


def test_receipt_arithmetic_and_snapshot_coverage(fixture, tmp_path, capsys):
    run, price = fixture
    grade = _unit("production", "a")
    grade["cost"] = {"amortized_subscription_usd": 6, "list_price_equivalent_usd": 900}
    carried = _unit("production", "b")
    carried["usage"] = grade["usage"] + carried["usage"]
    carried["carried_calls"] = 1
    fully_carried = {
        **grade,
        "carried_calls": 1,
        "cost": {"amortized_subscription_usd": 0.0},
    }
    write_json(
        run / "grading" / "units.json",
        {"old": grade, "new": carried, "fully-carried": fully_carried},
    )
    rubric = _unit("production", "c", role="writer")
    for plan in ("one", "two"):
        write_json(
            run / "report-rubric" / "report-quality-v1" / plan / "schedule.json",
            {"units": {"rubric": rubric}},
        )
    write_json(
        run / "ledger.json",
        {"collection_units": {"excluded": _unit("production", "d")}},
    )
    plan = tmp_path / "plans.yaml"
    plan.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "units": {
                    key: {
                        "plan_usd": 100,
                        "window_seconds": 100,
                        "billing_period_seconds": 1000,
                        "window_share": 0.2,
                    }
                    for key in ("old", "new", "rubric")
                },
            }
        )
    )
    assert (
        cli.main(
            [
                "insight",
                "cost-receipt",
                "--run",
                str(run),
                "--price-table",
                str(price),
                "--reference-model",
                "reference",
                "--plan-prices",
                str(plan),
            ]
        )
        == 0
    )
    receipt = read_json(run / "report" / "cost-receipt.json")
    total = receipt["total"]
    assert total["calls"] == 3
    assert total["tokens_in"] == 3_000_000 and total["tokens_out"] == 600_000
    assert total["billed_usd"] == 0
    assert total["amortized_usd"] == 10
    assert total["list_equivalent_usd"] == pytest.approx(3 * (1 + 0.1 + 1.2 + 1.2))
    assert total["reference_usd"] == pytest.approx(3 * (4 + 1.6 + 3.6 + 2))
    [zero] = [row for row in receipt["rows"] if row["calls"] == 0]
    assert (
        zero["billed_usd"] == zero["list_equivalent_usd"] == zero["reference_usd"] == 0
    )
    assert receipt["percent_of_reference"]["list_equivalent"] == pytest.approx(
        100 * 10.5 / 33.6
    )
    assert receipt["percent_of_reference"]["amortized"] == pytest.approx(
        100 * 10 / 33.6
    )
    assert receipt["rates"]["reference"]["cache_read_basis"] == "input rate fallback"
    assert (
        receipt["rates"]["reference"]["cache_write_basis"]
        == "5m cache-write rate (TTL assumed)"
    )
    assert "Collection excluded" in capsys.readouterr().out
    assert (run / "report" / "cost-receipt.md").is_file()


def test_unpriced_calls_do_not_turn_into_zero(fixture):
    run, price = fixture
    grading = run / "grading"
    write_json(
        grading / "units.json",
        {
            "known": _unit("production", "a", subscription=False),
            "unknown": _unit("unpriced-model", "b"),
        },
    )
    write_json(
        run / "report-rubric" / "report-quality-v1" / "plan" / "schedule.json",
        {
            "units": {
                "missing-usage": {"role": "writer", "usage": [], "unmeasured_calls": 1}
            },
        },
    )
    assert (
        cli.main(
            [
                "insight",
                "cost-receipt",
                "--run",
                str(run),
                "--price-table",
                str(price),
                "--reference-model",
                "reference",
            ]
        )
        == 0
    )
    receipt = read_json(run / "report" / "cost-receipt.json")
    total = receipt["total"]
    assert total["calls"] == 3
    assert total["list_equivalent_usd"] is None and total[
        "known_list_equivalent_usd"
    ] == pytest.approx(3.5)
    assert total["reference_usd"] is None and total[
        "known_reference_usd"
    ] == pytest.approx(22.4)
    assert total["billed_usd"] is None and total["amortized_usd"] is None
    assert receipt["unpriced"] == [
        {
            "unit_id": "unknown",
            "call_digest": "b" * 64,
            "column": "list_equivalent",
            "model": "unpriced-model",
            "reason": "no rate for model",
        },
        {"unit_id": "missing-usage", "calls": 1, "reason": "token usage unavailable"},
    ]


def test_unpriced_columns_identify_the_model_and_invalid_cache_counts(fixture):
    run, price = fixture
    unit = _unit("production", "a")
    unit["usage"][0]["tokens_in"] = 400_000
    write_json(run / "grading" / "units.json", {"invalid": unit})
    cost_receipt(run, price_table=price, reference_model="missing-reference")
    receipt = read_json(run / "report" / "cost-receipt.json")
    assert receipt["total"]["list_equivalent_usd"] is None
    assert [
        (row["column"], row["model"], row["reason"]) for row in receipt["unpriced"]
    ] == [
        ("list_equivalent", "production", "invalid cache token counts"),
        ("reference", "missing-reference", "no rate for model"),
    ]


def test_null_cost_metadata_and_missing_rubric_usage(fixture):
    run, _ = fixture
    write_json(run / "grading" / "grading.json", {"grading_cost": None})
    schedule = run / "report-rubric" / "report-quality-v1" / "plan" / "schedule.json"
    write_json(schedule, {"rubric_cost": None})
    assert _read_units(run) == (
        [],
        ["Grading usage unavailable", "Rubric plan plan has incomplete unit usage"],
    )
    write_json(
        schedule, {"rubric_cost": {"by_role": {"writer": {"calls": 1}}}, "units": {}}
    )
    assert _read_units(run)[1][-1] == "Rubric plan plan has incomplete unit usage"


def test_default_receipt_matches_golden(fixture):
    run, price = fixture
    write_json(run / "grading" / "units.json", {"grading": _unit("production", "a")})
    cost_receipt(run, price_table=price, reference_model="reference")
    golden = ROOT / "fixtures" / "insight" / "cost-receipt.md"
    assert (run / "report" / "cost-receipt.md").read_bytes() == golden.read_bytes()
    assert "collection" not in read_json(run / "report" / "cost-receipt.json")


def _request(prompt):
    return {
        "prompt_tokens": prompt,
        "tokens_in": 100,
        "tokens_out": 50,
        "tokens_cached": 20,
    }


@pytest.mark.parametrize(
    ("prompt", "rate_factor", "band"),
    [
        (199_999, 1, "standard"),
        (200_000, 2, "long"),
        (200_001, 2, "long"),
    ],
)
def test_request_prompt_size_selects_band(prompt, rate_factor, band):
    unit = _unit("grok-4.6", "a")
    unit["usage"][0]["request_usage"] = [_request(prompt)]
    rows, _, _ = price_units([("grading", "unit", unit)], load_price_table())
    [row] = rows
    assert row["list_equivalent_usd"] == pytest.approx(0.00047 * rate_factor)
    assert row["bands"][0]["band"] == band


@pytest.mark.parametrize("plain", [1000, 5000])
def test_collection_prices_claude_cache_writes_once(fixture, plain):
    _, price = fixture
    cell = {
        "arm_id": "claude",
        "question_id": "q1",
        "status": "ok",
        "auth": "subscription",
        "model": "production",
        "usage": _claude_usage_row(
            {
                "input_tokens": plain,
                "cache_read_input_tokens": 200,
                "cache_creation_input_tokens": 3000,
                "output_tokens": 100,
            }
        ),
    }
    row = _collection_cell(cell, {}, {}, load_price_table(price), "2026-01-01")
    assert row["usd"] == pytest.approx((plain * 2 + 12_700) / 1_000_000)


def test_null_request_usage_prices_short_aggregate_without_band_warning():
    cell = {
        "arm_id": "grok-native.research",
        "question_id": "q1",
        "status": "ok",
        "auth": "subscription",
        "model": "grok-4.6",
        "request_usage": None,
        "usage": {
            "input_tokens": 80,
            "cache_read_input_tokens": 20,
            "output_tokens": 50,
        },
    }
    row = _collection_cell(cell, {}, {}, load_price_table(), None)
    assert row["usd"] == pytest.approx(0.00047)
    assert "band" not in row


@pytest.mark.parametrize(
    "writer_source",
    [
        "current-plan", "unmeasured", "reused", "reused-unmeasured",
        "failed-shared", "failed-shared-by-unit", "missing-shared",
    ],
)
def test_collection_and_cost_per_finished_report(fixture, capsys, writer_source):
    reuse_writer = writer_source.startswith("reused")
    unmeasured = writer_source.endswith("unmeasured")
    missing_shared = writer_source == "missing-shared"
    run, _ = fixture
    search, native, legacy = "exa.search", "grok-native.research", "grok-native.search"
    profiles = {
        arm: {
            "profile": read_json(
                ROOT / "config" / "insight" / "profiles" / f"{arm}.json"
            )
        }
        for arm in (search, native, legacy)
    }
    profiles[search]["profile"]["params"]["query"] = "{{OBJECTIVE}}"
    # A second API setup shares the same query planner output.
    profiles["second.search"] = profiles[search]
    write_json(
        run / "ledger.json",
        {
            "spent": {search: 0.18},
            "reconciled": {f"q2/{search}": {"actual_usd": 0.08}},
        },
    )
    for question, arm, status, extra in (
        ("q1", search, "ok", {"cost": {"usd": 0.10, "basis": "measured"}}),
        ("q2", search, "failed", {"cost": {"usd": 0.09, "basis": "estimate"}}),
        ("q1", "second.search", "ok", {"cost": {"usd": 0.20, "basis": "measured"}}),
        (
            "q1",
            native,
            "ok",
            {
                "model": "grok-4.6",
                "request_usage": [_request(199_999), _request(200_000)],
            },
        ),
        (
            "q1",
            legacy,
            "ok",
            {
                "model": "grok-4.6",
                "usage": {
                    "input_tokens": 300_000,
                    "cache_read_input_tokens": 20,
                    "output_tokens": 50,
                },
            },
        ),
    ):
        write_json(
            run / "cells" / question / f"{arm}.json",
            {"question_id": question, "arm_id": arm, "status": status, **extra},
        )
    planner = _unit("claude-fable-5-2", "a")["usage"]
    for question in ("q1", "q2"):
        if missing_shared and question == "q2":
            continue
        path = run / "query-writer" / f"{question}.json"
        if writer_source == "failed-shared":
            write_json(path.with_suffix(".failed-usage.json"), planner)
        elif writer_source == "failed-shared-by-unit":
            write_json(
                path.with_suffix(".failed-usage.json"),
                {"usage": [], "units": [{"unit_id": "a" * 64, "usage": planner}]},
            )
        else:
            write_json(path, {"usage": planner})
    write_json(run / "query-writer" / "q1" / f"{search}.failed-usage.json", [])
    plan = run / "report-rubric" / "report-quality-v1" / "plan"
    writer = _unit("claude-fable-5-2", "b", role="writer")
    writer["writer_jobs"] = {"b" * 64: ["q1", search]}
    writer["writer_keys"] = {"b" * 64: "writer-key"}
    writer["status"] = "succeeded"
    if unmeasured:
        writer["unmeasured_calls"] = 1
    if reuse_writer:
        failed = {**writer, "status": "failed", "unmeasured_calls": 1}
        unusable = {**writer, "unusable_calls": ["writer-key"], "unmeasured_calls": 1}
        for directory, attempt in (("a-failed", failed), ("b-unusable", unusable)):
            write_json(
                plan.parent / directory / "schedule.json",
                {"units": {"writer": attempt}},
            )
        write_json(
            plan.parent / "prior" / "schedule.json", {"units": {"writer": writer}}
        )
    judge = _unit("claude-fable-5-2", "c")
    write_json(
        run / "grading" / "units.json", {"grade": _unit("claude-fable-5-2", "d")}
    )
    write_json(
        plan / "schedule.json",
        {
            "plan_id": "plan",
            "questions": ["q1", "q2"],
            "arms": [search, native],
            "units": {"judge": judge}
            if reuse_writer
            else {"writer": writer, "judge": judge},
            "writer_call_keys": [
                {"question": "q1", "arm": search, "key": "writer-key"}
            ],
        },
    )
    write_json(
        run / "manifest.json", {"profiles": profiles, "assignments": {native: ["q1"]}}
    )
    write_json(
        plan / "reports.json",
        {
            "plan_id": "plan",
            "reports": [
                {"question": "q1", "arm": search, "origin": "writer"},
                {"question": "q1", "arm": native, "origin": "native"},
            ],
        },
    )
    assert (
        cli.main(["insight", "cost-receipt", "--run", str(run), "--include-collection"])
        == 0
    )
    markdown = capsys.readouterr().out
    assert "band: unknown (up to 2× standard)" in markdown
    receipt = read_json(run / "report" / "cost-receipt.json")
    collection = receipt["collection"]
    assert collection["by_arm"][search] == {"usd": 0.18, "basis": "ledger"}
    assert collection["by_arm"][native]["usd"] == pytest.approx(0.00141)
    rows = {(row["arm"], row["question"]): row for row in collection["cells"]}
    assert rows[search, "q2"]["usd"] == 0.08
    assert rows[legacy, "q1"]["band"] == "unknown"
    assert rows[legacy, "q1"]["max_band_ratio"] == 2
    assert rows[legacy, "q1"]["usd"] == pytest.approx(0.60031)
    search_report, native_report = collection["finished_reports"]
    assert search_report["finished_reports"] == native_report["finished_reports"] == 1
    writer_usd = 4 + 0.04 + 3 + 8
    if missing_shared:
        assert rows[search, "q2"]["planner_usd"] is None
        assert rows[search, "q1"]["planner_usd"] == pytest.approx(writer_usd / 2)
        assert search_report["planner_usd"] is None
    else:
        assert search_report["planner_usd"] == pytest.approx(writer_usd * 1.5)
    if unmeasured:
        assert search_report["writer_usd"] is None
    else:
        assert search_report["writer_usd"] == pytest.approx(writer_usd)
    if unmeasured or missing_shared:
        assert search_report["usd_per_finished_report"] is None
    else:
        assert search_report["usd_per_finished_report"] == pytest.approx(
            0.18 + writer_usd * 2.5
        )
    assert native_report["planner_usd"] == native_report["writer_usd"] == 0
    assert native_report["usd_per_finished_report"] == pytest.approx(0.00141)
    assert receipt["total"]["reference_usd"] == pytest.approx(2 * writer_usd)


@pytest.mark.parametrize("gap_basis", ["subscription", "api", "missing usage"])
@pytest.mark.parametrize("unsettled", [None, "pending", "unreconciled"])
def test_subscription_gap_is_priced_and_unattributed_ledger_subset_is_unavailable(
    fixture, capsys, gap_basis, unsettled
):
    run, _ = fixture
    arm = "exa.search"
    write_json(
        run / "manifest.json", {"profiles": {arm: {"profile": {"followup": True}}}}
    )
    ledger = {"spent": {arm: 0.30}}
    if unsettled:
        ledger = {"spent": {arm: 0.20}, unsettled: {"arm_id": arm}}
    write_json(run / "ledger.json", ledger)
    for question in ("q1", "q2"):
        write_json(
            run / "cells" / question / f"{arm}.json",
            {
                "question_id": question,
                "arm_id": arm,
                "status": "ok",
                "cost": {"usd": 0.10, "basis": "measured"},
                "gap_call": {
                    "model_calls": 1,
                    "model": "claude-fable-5-2",
                    "cost": {"basis": "api" if gap_basis == "api" else "subscription"},
                    "usage": None
                    if gap_basis == "missing usage"
                    else {
                        "input": 1_000_000,
                        "output": 0,
                    },
                },
            },
        )
        write_json(
            run / "query-writer" / f"{question}.json",
            {"usage": _unit("claude-fable-5-2", "a")["usage"]},
        )
    plan = run / "report-rubric" / "report-quality-v1" / "plan"
    write_json(
        plan / "schedule.json", {"plan_id": "plan", "questions": ["q1"], "arms": [arm]}
    )
    write_json(
        plan / "reports.json",
        {
            "plan_id": "plan",
            "reports": [
                {"question": "q1", "arm": arm, "origin": "native"},
            ],
        },
    )
    assert (
        cli.main(["insight", "cost-receipt", "--run", str(run), "--include-collection"])
        == 0
    )
    receipt = read_json(run / "report" / "cost-receipt.json")["collection"]
    assert receipt["by_arm"][arm]["usd"] == (None if unsettled else 0.30)
    assert "latest saved attempt per cell" in capsys.readouterr().out
    [report] = receipt["finished_reports"]
    assert report["collection_usd"] is None
    if not unsettled:
        assert "ledger spend" in report["collection_reason"]
    assert report["usd_per_finished_report"] is None
    planner = 4 + 0.04 + 3 + 8
    if gap_basis == "missing usage":
        assert report["planner_usd"] is None
    else:
        assert report["planner_usd"] == pytest.approx(planner + (8 if gap_basis == "subscription" else 0))
