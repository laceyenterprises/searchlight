"""Price the saved grading and rubric unit snapshots without making calls."""

from collections import Counter, defaultdict
from datetime import UTC, datetime
from math import fsum, isfinite

import yaml

from ..cost_model import (
    STANDARD_RATE_VARIANTS,
    TOKENS_PER_MTOK,
    effective_model_rates,
    load_price_table,
)
from ..kernel.runner import model_matches_pin
from .catalog import InsightError
from .receipts import _write_atomic
from .run import read_json, write_json

REFERENCE_MODEL = "claude-fable-5-2"
SCOPE = "Grading and rubric only. Collection excluded."
TOKENS = ("tokens_in", "tokens_out", "tokens_cached", "tokens_cache_write")
AMOUNTS = ("billed", "amortized", "list_equivalent", "reference")


def _known_sum(amounts):
    known = [amount for amount in amounts if amount is not None]
    return fsum(known) if known else None


def _rates(table, model, on_date):
    key = STANDARD_RATE_VARIANTS.get(model, model)
    if key not in table.models and model:
        key = next((pin for pin in table.models if model_matches_pin(pin, model)), key)
    if key not in table.models:
        return None
    entry = effective_model_rates(table.models[key], on_date)
    input_rate = entry["input_usd_per_mtok"]
    read_rate = entry.get("cached_input_usd_per_mtok")
    write_rate = entry.get("cache_write_usd_per_mtok")
    write_basis = "published cache-write rate"
    if write_rate is None:
        # Unit usage has no TTL split. Use the shortest priced retention.
        for field in (
            "cache_write_5m",
            "cache_write_30m",
            "cache_write_1h",
            "cache_write_12h",
        ):
            if (write_rate := entry.get(f"{field}_usd_per_mtok")) is not None:
                write_basis = f"{field.removeprefix('cache_write_')} cache-write rate (TTL assumed)"
                break
    return {
        "model": key,
        "rate_basis": entry["rate_basis"],
        "source": entry["source"],
        "as_of": str(entry["as_of"]),
        "input_usd_per_mtok": input_rate,
        "output_usd_per_mtok": entry["output_usd_per_mtok"],
        "cache_read_usd_per_mtok": input_rate if read_rate is None else read_rate,
        "cache_read_basis": "input rate fallback"
        if read_rate is None
        else "published cache-read rate",
        "cache_write_usd_per_mtok": input_rate if write_rate is None else write_rate,
        "cache_write_basis": "input rate fallback"
        if write_rate is None
        else write_basis,
        "max_short_context_input_tokens": entry.get("max_short_context_input_tokens"),
    }


def _price(call, rate):
    if rate is None:
        return None, "no rate for model"
    limit = rate["max_short_context_input_tokens"]
    if limit is not None and call["tokens_in"] > limit:
        return None, "long-context pricing requires per-request usage"
    reads, writes = call["tokens_cached"], call.get("tokens_cache_write") or 0
    plain = call["tokens_in"] - reads - writes
    if plain < 0:
        return None, "invalid cache token counts"
    return (
        plain * rate["input_usd_per_mtok"]
        + reads * rate["cache_read_usd_per_mtok"]
        + writes * rate["cache_write_usd_per_mtok"]
        + call["tokens_out"] * rate["output_usd_per_mtok"]
    ) / TOKENS_PER_MTOK, None


def _plan_prices(path):
    if path is None:
        return {}
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError:
        raise InsightError("invalid plan-prices YAML") from None
    if (
        not isinstance(document, dict)
        or document.get("version") != 1
        or not isinstance(document.get("units"), dict)
    ):
        raise InsightError("plan prices need version 1 and a units mapping")
    fields = ("plan_usd", "window_seconds", "billing_period_seconds", "window_share")
    for entry in document["units"].values():
        if (
            not isinstance(entry, dict)
            or entry.keys() != set(fields)
            or any(
                type(v) not in (int, float) or not isfinite(v) or v < 0
                for v in entry.values()
            )
            or not 0 < entry["window_seconds"] <= entry["billing_period_seconds"]
            or entry["window_share"] > 1
        ):
            raise InsightError("invalid plan price or quota attribution")
    return document["units"]


def _line(source, uid, unit, rates, plans, reference_model):
    # A replacement grading unit may start with replies already metered under
    # its predecessor's ID. Only its new rows are attributable to this unit.
    usage = unit["usage"][unit.get("carried_calls", 0) :]
    missing = unit.get("unmeasured_calls", 0)
    models = sorted({call["model"] for call in usage if call.get("model")})
    unpriced = []
    columns = ("list_equivalent",)
    if reference_model is not None:
        columns += ("reference",)
    amounts = {kind: [] for kind in columns}
    for call in usage:
        for kind in columns:
            pin = call.get("model") if kind == "list_equivalent" else reference_model
            amount, reason = _price(call, rates(pin))
            amounts[kind].append(amount)
            if reason:
                unpriced.append(
                    {
                        "call_digest": call["call_digest"],
                        "model": pin,
                        "column": kind,
                        "reason": reason,
                    }
                )
    if missing:
        unpriced.append({"calls": missing, "reason": "token usage unavailable"})
    bases = Counter(call.get("billing_basis") or "unknown" for call in usage)
    billed = (
        0.0
        if not missing and bases.keys() <= {"subscription", "local"}
        else None
    )
    amortized = (unit.get("cost") or {}).get("amortized_subscription_usd")
    basis = "kernel estimate" if amortized is not None else None
    plan = plans.get(uid)
    if amortized is None and plan is not None:
        amortized = (
            plan["plan_usd"]
            * (plan["window_seconds"] / plan["billing_period_seconds"])
            * plan["window_share"]
        )
        basis = "plan-prices estimate"
    return {
        "source": source,
        "unit_id": uid,
        "role": unit["role"],
        "worker_class": unit.get("worker_class"),
        "models": models,
        "calls": len(usage) + missing,
        "billing_basis": dict(bases),
        **{field: sum(call.get(field) or 0 for call in usage) for field in TOKENS},
        "unreported_cache_write_calls": sum(
            call.get("tokens_cache_write") is None for call in usage
        ),
        "billed_usd": billed,
        "amortized_usd": amortized,
        "amortized_basis": basis,
        **({"plan_attribution": plan} if basis == "plan-prices estimate" else {}),
        **{
            f"{key}_usd": fsum(values) if not missing and None not in values else None
            for key, values in amounts.items()
        },
        "known_list_equivalent_usd": _known_sum(amounts["list_equivalent"]),
        "known_reference_usd": _known_sum(amounts.get("reference", ())),
        "unpriced": unpriced,
    }


def summarize(rows, *, complete=True, empty_is_zero=False):
    result = {key: sum(row[key] for row in rows) for key in ("calls", *TOKENS)}
    for kind in AMOUNTS:
        field = f"{kind}_usd"
        amounts = [row.get(field) for row in rows]
        result[f"known_{field}"] = _known_sum(
            row.get(f"known_{field}", row.get(field)) for row in rows
        )
        result[field] = (
            fsum(amounts)
            if complete and (amounts or empty_is_zero) and None not in amounts
            else None
        )
    return result


def price_units(units, table, *, reference_model=None, plans=None):
    on_date = datetime.now(UTC).date()
    rates = {}

    def lookup(model):
        if model not in rates:
            rates[model] = _rates(table, model, on_date)
        return rates[model]

    if reference_model:
        lookup(reference_model)
    rows = []
    for source, uid, unit in units:
        if (
            len(unit["usage"]) > unit.get("carried_calls", 0)
            or unit.get("unmeasured_calls")
            or (unit.get("cost") or {}).get("amortized_subscription_usd") is not None
        ):
            rows.append(_line(source, uid, unit, lookup, plans or {}, reference_model))
    return (
        rows,
        {pin: rate for pin, rate in rates.items() if rate is not None},
        on_date.isoformat(),
    )


def _read_units(run_dir):
    grading = run_dir / "grading"
    unit_path = grading / "units.json"
    method_path = grading / "grading.json"
    grading_units = read_json(unit_path) if unit_path.is_file() else {}
    rubric_units = {}
    gaps = []
    if method_path.is_file():
        meter = read_json(method_path).get("grading_cost") or {}
        saved = sum(
            len(row["usage"]) - row.get("carried_calls", 0)
            for row in grading_units.values()
        )
        recorded = sum(role["calls"] for role in meter.get("by_role", {}).values())
        if recorded > saved:
            gaps.append(f"{recorded - saved} grading calls have no unit usage")
        if (
            meter.get("legacy_unmetered")
            or meter.get("interrupted")
            or meter.get("in_progress")
        ):
            gaps.append("Grading meter indicates incomplete coverage")
        if not grading_units and not meter:
            gaps.append("Grading usage unavailable")
    elif not grading_units:
        gaps.append("Grading usage unavailable")
    rubric_root = run_dir / "report-rubric"
    for path in sorted(rubric_root.glob("*/*/schedule.json")):
        if any(
            item.is_symlink()
            for item in (rubric_root, path.parent.parent, path.parent, path)
        ):
            gaps.append("A rubric schedule uses a symbolic link and was skipped")
            continue
        schedule = read_json(path)
        meter = schedule.get("rubric_cost") or {}
        units = schedule.get("units", {})
        recorded = sum(role["calls"] for role in meter.get("by_role", {}).values())
        saved = sum(
            len(row["usage"]) + row.get("unmeasured_calls", 0)
            for row in units.values()
        )
        if (
            meter.get("legacy_unmetered")
            or "units" not in schedule
            or recorded > saved
        ):
            gaps.append(f"Rubric plan {path.parent.name} has incomplete unit usage")
        for uid, row in units.items():
            previous = rubric_units.get(uid)
            if previous is None or (row.get("attempt", 1), len(row["usage"])) > (
                previous.get("attempt", 1),
                len(previous["usage"]),
            ):
                rubric_units[uid] = row
    return [
        (source, uid, row)
        for source, units in (("grading", grading_units), ("rubric", rubric_units))
        for uid, row in sorted(units.items())
    ], gaps


def money(value):
    return "not available" if value is None else f"${value:,.6f}"


def _markdown(receipt):
    lines = [
        f"# Cost receipt for {receipt['run']}",
        "",
        SCOPE,
        "",
        f"Reference model `{receipt['reference_model']}`. Both list-price columns are estimates for the recorded tokens. "
        "Billed shows incremental per-call charges where the billing basis establishes them. "
        "Amortized figures are estimates from the kernel or supplied plan attribution.",
        "",
        "| Work | Role | Class | Model | Calls | Input / output | Cache read / write | Billed | Amortized estimate | List equivalent estimate | Reference estimate |",
        "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in [*receipt["rows"], receipt["total"]]:
        labels = [
            row.get("source", "**Total**"),
            row.get("role", ""),
            row.get("worker_class") or "",
            ", ".join(row.get("models", [])),
        ]
        lines.append(
            "| "
            + " | ".join(
                [
                    *(label.replace("|", r"\|") for label in labels),
                    f"{row['calls']:,}",
                    f"{row['tokens_in']:,} / {row['tokens_out']:,}",
                    f"{row['tokens_cached']:,} / {row['tokens_cache_write']:,}",
                    *(money(row[f"{key}_usd"]) for key in AMOUNTS),
                ]
            )
            + " |"
        )
    for key, value in receipt["percent_of_reference"].items():
        if value is not None:
            lines += [
                "",
                f"Grading and rubric {key.replace('_', ' ')} estimate is {value:.1f}% of the reference estimate.",
            ]
    lines += [
        "",
        "## Rates used",
        "",
        "Rates in USD per million tokens. Input includes cache tokens. Cache writes show reported counts only.",
        "",
    ]
    for model, rate in receipt["rates"].items():
        lines.append(
            f"- `{model}` ({rate['rate_basis']}, {rate['as_of']}) input {rate['input_usd_per_mtok']}, "
            f"output {rate['output_usd_per_mtok']}, cache read {rate['cache_read_usd_per_mtok']} ({rate['cache_read_basis']}), "
            f"cache write {rate['cache_write_usd_per_mtok']} ({rate['cache_write_basis']}). {rate['source']}"
        )
    if receipt["gaps"] or receipt["unpriced"]:
        lines += ["", "## Coverage gaps and unpriced calls", ""]
        lines.extend(f"- {gap}." for gap in receipt["gaps"])
        for row in receipt["unpriced"]:
            detail = (
                f"{row['call_digest']} ({row['model']}, {row['column']})"
                if "call_digest" in row
                else f"{row['calls']} calls"
            )
            lines.append(f"- `{row['unit_id']}` {detail}. {row['reason']}.")
    return "\n".join(lines) + "\n"


def report_directory(run_dir, *parts):
    path = run_dir
    for part in ("report", *parts):
        path /= part
        if path.is_symlink():
            raise InsightError("Insight report directories cannot be symbolic links")
        path.mkdir(mode=0o700, exist_ok=True)
    return path


def write_report(out, name, data, markdown):
    write_json(out / f"{name}.json", data, private=True)
    _write_atomic(out / f"{name}.md", markdown.encode(), private=True)


def cost_receipt(
    run_dir, *, reference_model=REFERENCE_MODEL, price_table=None, plan_prices=None
):
    table = load_price_table(price_table)
    units, gaps = _read_units(run_dir)
    rows, rates, on_date = price_units(
        units, table, reference_model=reference_model, plans=_plan_prices(plan_prices)
    )
    groups = defaultdict(list)
    for row in rows:
        groups[
            (row["source"], row["role"], row["worker_class"], tuple(row["models"]))
        ].append(row)
    total = summarize(rows, complete=not gaps)
    reference = total["reference_usd"]
    receipt = {
        "run": run_dir.resolve().name,
        "scope": SCOPE,
        "reference_model": reference_model,
        "pricing_date": on_date,
        "rates": rates,
        "estimate_columns": list(AMOUNTS[1:]),
        "rows": [
            {
                "source": source,
                "role": role,
                "worker_class": worker,
                "models": list(models),
                **summarize(group),
            }
            for (source, role, worker, models), group in groups.items()
        ],
        "total": total,
        "units": rows,
        "gaps": gaps,
        "unpriced": [
            {"unit_id": row["unit_id"], **call}
            for row in rows
            for call in row["unpriced"]
        ],
        "percent_of_reference": {
            kind: total[f"{kind}_usd"] / reference * 100
            if reference and total[f"{kind}_usd"] is not None
            else None
            for kind in ("amortized", "list_equivalent")
        },
    }
    markdown = _markdown(receipt)
    write_report(report_directory(run_dir), "cost-receipt", receipt, markdown)
    return markdown
