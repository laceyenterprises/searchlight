"""Receipt arithmetic using saved per-call usage and optional cost."""

import pytest
import yaml

from sew import cli
from sew.insight.cost_receipt import _read_units, cost_receipt
from sew.insight.run import read_json, write_json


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
    assert zero["billed_usd"] == zero["list_equivalent_usd"] == zero["reference_usd"] == 0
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
