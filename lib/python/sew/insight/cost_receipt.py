"""Price saved Insight receipts and unit snapshots offline."""

from collections import Counter, defaultdict
from datetime import UTC, datetime
from math import fsum, isclose, isfinite

import yaml

from ..cost_model import (
    STANDARD_RATE_VARIANTS,
    TOKENS_PER_MTOK,
    effective_model_rates,
    load_price_table,
)
from ..kernel.runner import model_matches_pin
from ..harnesses.grok import request_usage as grok_request_usage
from .catalog import WRITER_SLOTS, InsightError, slots
from .cost import harness_usage_call, number
from .receipts import _write_atomic
from .run import failed_writer_usage_rows, read_cells, read_json, write_json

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
    rate = _token_rates(entry, key)
    if band := entry.get("long_context_band"):
        rate["long_context_band"] = _token_rates({**entry, **band}, key)
    return rate


def _token_rates(entry, key):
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


def _price(call, rate, *, check_limit=True):
    if rate is None:
        return None, "no rate for model"
    limit = rate["max_short_context_input_tokens"]
    if check_limit and limit is not None and call["tokens_in"] > limit:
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


_TOKEN_RATE_FIELDS = tuple(
    f"{bucket}_usd_per_mtok"
    for bucket in (
        "input",
        "output",
        "cache_read",
        "cache_write",
    )
)


def _price_usage(call, rate, *, allow_standard_estimate):
    requests = call.get("request_usage")
    if requests is None and "prompt_tokens" in call:
        requests = [call]
    if rate is None:
        return None, "no rate for model", {}
    limit = rate["max_short_context_input_tokens"]
    long = rate.get("long_context_band")
    if requests is not None:
        if not isinstance(requests, list) or not requests:
            return None, "request usage unavailable", {}
        amounts, bands = [], set()
        for request in requests:
            if not isinstance(request, dict) or any(
                type(request.get(field)) is not int or request[field] < 0
                for field in (
                    "tokens_in",
                    "tokens_out",
                    "tokens_cached",
                    "prompt_tokens",
                )
            ):
                return None, "incomplete request usage", {}
            above = limit is not None and request["prompt_tokens"] > limit
            if above and long is None:
                return None, "no long-context rate for model", {}
            amount, reason = _price(request, long if above else rate, check_limit=False)
            if reason:
                return None, reason, {}
            amounts.append(amount)
            bands.add("long" if above else "standard")
        return (
            fsum(amounts),
            None,
            {"band": next(iter(bands)) if len(bands) == 1 else "mixed"},
        )
    if limit is None or not allow_standard_estimate or call["tokens_in"] <= limit:
        return (*_price(call, rate), {})
    amount, reason = _price(call, rate, check_limit=False)
    if reason is not None:
        return None, reason, {}
    ratios = [1.0]
    if long:
        for field in _TOKEN_RATE_FIELDS:
            if rate[field]:
                ratios.append(long[field] / rate[field])
            elif long[field]:
                ratios = []  # A zero standard rate gives no finite ratio.
                break
    return (
        amount,
        None,
        {"band": "unknown", "max_band_ratio": max(ratios) if long and ratios else None},
    )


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


def _line(source, uid, unit, rates, plans, reference_model, allow_standard_estimate):
    # A replacement grading unit may start with replies already metered under
    # its predecessor's ID. Only its new rows are attributable to this unit.
    usage = unit["usage"][unit.get("carried_calls", 0) :]
    # A single metered unit call may wrap multiple provider requests.
    if "request_usage" in unit and len(unit["usage"]) == len(usage) == 1:
        usage = [{**usage[0], "request_usage": unit["request_usage"]}]
    missing = unit.get("unmeasured_calls", 0)
    models = sorted({call["model"] for call in usage if call.get("model")})
    unpriced, bands = [], []
    columns = ("list_equivalent",)
    if reference_model is not None:
        columns += ("reference",)
    amounts = {kind: [] for kind in columns}
    for call in usage:
        for kind in columns:
            pin = call.get("model") if kind == "list_equivalent" else reference_model
            amount, reason, band = _price_usage(
                call, rates(pin), allow_standard_estimate=allow_standard_estimate
            )
            if band:
                bands.append(
                    {"call_digest": call["call_digest"], "column": kind, **band}
                )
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
    billed = 0.0 if not missing and bases.keys() <= {"subscription", "local"} else None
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
        **({"bands": bands} if bands else {}),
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


def price_units(
    units, table, *, reference_model=None, plans=None, allow_standard_estimate=False
):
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
            rows.append(
                _line(
                    source,
                    uid,
                    unit,
                    lookup,
                    plans or {},
                    reference_model,
                    allow_standard_estimate,
                )
            )
    return (
        rows,
        {
            pin: {
                key: value for key, value in rate.items() if key != "long_context_band"
            }
            for pin, rate in rates.items()
            if rate is not None
        },
        on_date.isoformat(),
    )


def _rubric_schedules(run_dir):
    root = run_dir / "report-rubric"
    for path in sorted(root.glob("*/*/schedule.json")):
        if not any(
            item.is_symlink() for item in (root, path.parent.parent, path.parent, path)
        ):
            yield path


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
            len(row["usage"]) + row.get("unmeasured_calls", 0) for row in units.values()
        )
        if meter.get("legacy_unmetered") or "units" not in schedule or recorded > saved:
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


def _optional_json(path):
    if not path.is_symlink() and path.is_file():
        return read_json(path)
    return {}


def _complete_sum(amounts):
    amounts = list(amounts)
    return fsum(amounts) if None not in amounts else None


def _collection_cell(cell, profile, ledger, table, on_date):
    arm, question = cell["arm_id"], cell["question_id"]
    cost = cell.get("cost") or {}
    row = {"arm": arm, "question": question, "status": cell.get("status")}
    harness = profile.get("harness") or cell.get("harness")
    requests = cell.get("request_usage")
    if harness or cell.get("auth") == "subscription" or requests is not None:
        usage = cell.get("usage") or {}
        model = cell.get("model")
        if not model:
            model = (cell.get("request") or {}).get("body", {}).get("model")
        rate = _rates(table, model, on_date)
        call = harness_usage_call(usage, model)
        if "input_tokens" in usage:
            call = grok_request_usage(usage)
            if call is not None:
                del call["prompt_tokens"]
        if requests is not None:
            call = {"request_usage": requests}
        if call is not None:
            usd, reason, band = _price_usage(call, rate, allow_standard_estimate=True)
        elif cost.get("basis") == "none" and cell.get("status") != "ok":
            usd, reason, band = 0.0, None, {}
        else:
            usd, reason, band = None, "token usage unavailable", {}
        return {
            **row,
            "usd": usd,
            "basis": "native list equivalent",
            "model": model,
            **band,
            **({"reason": reason} if reason else {}),
        }
    if any(
        (ledger.get(key) or {}).get("arm_id") == arm
        and ledger[key].get("question_id") == question
        for key in ("pending", "unreconciled")
    ):
        return {**row, "usd": None, "basis": "unsettled ledger entry"}
    settled = ledger.get("reconciled", {}).get(f"{question}/{arm}", {})
    amount = number(settled.get("actual_usd"))
    basis = (
        "reconciled ledger" if amount is not None else cost.get("basis", "no receipt")
    )
    if amount is None:
        amount = number(cost.get("marginal_usd", cost.get("usd")))
    return {**row, "usd": amount, "basis": basis}


def _writer_usage(plan, units, *, reuse_keys=None):
    """Associate local checkpoints and metered kernel calls with their reports."""
    jobs = defaultdict(list)
    for uid, unit in units.items():
        if unit["role"] != "writer":
            continue
        if reuse_keys is not None and unit.get("status", "succeeded") != "succeeded":
            continue
        calls = unit["usage"][unit.get("carried_calls", 0) :]
        job = unit.get("writer_job")
        if uid.startswith("local-"):
            if reuse_keys is not None and uid[6:] not in reuse_keys:
                continue
            if job is None:
                job = _optional_json(plan.parent / "calls" / f"{uid[6:]}.json").get(
                    "job"
                )
        if job:
            jobs[tuple(job)].extend(
                [*calls, *([None] * unit.get("unmeasured_calls", 0))]
            )
        else:
            writer_keys = unit.get("writer_keys", {})
            writer_jobs = {
                digest: tuple(job)
                for digest, job in unit.get("writer_jobs", {}).items()
                if reuse_keys is None
                or (
                    writer_keys.get(digest) in reuse_keys
                    and writer_keys[digest] not in unit.get("unusable_calls", ())
                )
            }
            for call in calls:
                if job := writer_jobs.get(call["call_digest"]):
                    jobs[job].append(call)
            if unit.get("unmeasured_calls", 0):
                # The unit total cannot attribute missing calls to individual jobs.
                for job in set(writer_jobs.values()):
                    jobs[job].append(None)
    return jobs


def _model_work(calls, table, on_date):
    if not calls:
        return None
    return _complete_sum(
        None
        if call is None
        else _price_usage(
            call,
            _rates(table, call.get("model"), on_date),
            allow_standard_estimate=False,
        )[0]
        for call in calls
    )


def _collection(run_dir, table, on_date):
    manifest = _optional_json(run_dir / "manifest.json")
    ledger = _optional_json(run_dir / "ledger.json")
    profiles = {
        arm: entry.get("profile", {})
        for arm, entry in manifest.get("profiles", {}).items()
    }
    rows, subscription_gaps = [], {}
    for _, cell in read_cells(run_dir, manifest):
        row = _collection_cell(
            cell, profiles.get(cell["arm_id"], {}), ledger, table, on_date
        )
        rows.append(row)
        gap = cell.get("gap_call") or {}
        if (
            gap.get("model_calls")
            and (gap.get("cost") or {}).get("basis") == "subscription"
        ):
            call = harness_usage_call(gap.get("usage") or {}, gap.get("model"))
            subscription_gaps[row["question"], row["arm"]] = _model_work(
                [call], table, on_date
            )
    by_arm = defaultdict(list)
    for row in rows:
        by_arm[row["arm"]].append(row)
    unsettled_arms = {
        (ledger.get(key) or {}).get("arm_id") for key in ("pending", "unreconciled")
    }
    totals, unattributed_arms = {}, set()
    for arm in sorted(set(profiles) | by_arm.keys() | ledger.get("spent", {}).keys()):
        cells = by_arm[arm]
        native = profiles.get(arm, {}).get("harness") or any(
            row["basis"] == "native list equivalent" for row in cells
        )
        recorded = number(ledger.get("spent", {}).get(arm)) if not native else None
        cell_total = _complete_sum(row["usd"] for row in cells) if cells else None
        if recorded is not None and (
            cell_total is None or not isclose(recorded, cell_total, abs_tol=1e-8)
        ):
            unattributed_arms.add(arm)
        totals[arm] = {
            "usd": None
            if arm in unsettled_arms
            else recorded
            if recorded is not None
            else cell_total,
            "basis": "ledger"
            if recorded is not None
            else "native list equivalent"
            if native
            else "cell receipts",
        }

    # The shared query is generated once per question across all consuming arms.
    needs_writer = {
        arm
        for arm, profile in profiles.items()
        if profile.get("fanout")
        or profile.get("followup")
        or slots(
            [profile.get(key) for key in ("params", "post_steps", "freshness_overlay")]
        )
        & WRITER_SLOTS
    }
    consumers = Counter(row["question"] for row in rows if row["arm"] in needs_writer)
    planner = {}
    for row in rows:
        question, arm = row["question"], row["arm"]
        rewrite_path = run_dir / "query-writer" / question / f"{arm}.json"
        rewrite = _optional_json(rewrite_path)
        failed_rewrite = rewrite_path.with_suffix(".failed-usage.json")
        if rewrite:
            amount = _model_work(rewrite.get("usage"), table, on_date)
        elif failed_rewrite.is_file():
            calls = _optional_json(failed_rewrite)
            amount = 0.0 if calls == [] else _model_work(calls, table, on_date)
        else:
            amount = 0.0
        if arm in needs_writer:
            if question not in planner:
                shared_path = run_dir / "query-writer" / f"{question}.json"
                shared = _optional_json(shared_path)
                calls = (
                    shared.get("usage")
                    if shared
                    else failed_writer_usage_rows(
                        _optional_json(shared_path.with_suffix(".failed-usage.json"))
                    )
                )
                planner[question] = _model_work(calls, table, on_date)
            shared_usd = planner[question]
            amount = _complete_sum(
                (
                    amount,
                    None if shared_usd is None else shared_usd / consumers[question],
                )
            )
        row["planner_usd"] = _complete_sum(
            (amount, subscription_gaps.get((question, arm), 0.0))
        )

    finished = []
    schedules = {path: read_json(path) for path in _rubric_schedules(run_dir)}
    for path, schedule in schedules.items():
        reports = _optional_json(path.with_name("reports.json"))
        if not reports or reports.get("plan_id") != schedule.get("plan_id"):
            continue
        jobs = _writer_usage(path.parent, schedule.get("units", {}))
        # Rubric plans can reuse an exact writer task from the shared checkpoint tree.
        reuse_keys = {row["key"] for row in schedule.get("writer_call_keys", ())}
        for sibling, sibling_schedule in schedules.items():
            if (
                not reuse_keys
                or sibling == path
                or sibling.parent.parent != path.parent.parent
            ):
                continue
            reused = _writer_usage(
                path.parent, sibling_schedule.get("units", {}), reuse_keys=reuse_keys
            )
            for job, calls in reused.items():
                jobs.setdefault(job, calls)
        completed = {
            (row["question"], row["arm"]): row["origin"] for row in reports["reports"]
        }
        questions = set(schedule.get("questions", ()))
        for arm in schedule.get("arms", ()):
            selected = [row for row in by_arm[arm] if row["question"] in questions]
            planned = questions & set(
                manifest.get("assignments", {}).get(arm, questions)
            )
            covering = planned <= {row["question"] for row in selected}
            unattributed = (
                len(selected) != len(by_arm[arm]) and arm in unattributed_arms
            )
            collection = (
                None
                if arm in unsettled_arms
                else totals[arm]["usd"]
                if len(selected) == len(by_arm[arm]) and arm in totals
                else None
                if unattributed
                else _complete_sum(row["usd"] for row in selected)
            )
            planner_usd = _complete_sum(row["planner_usd"] for row in selected)
            writer_usd = _complete_sum(
                _model_work(calls, table, on_date)
                for (question, setup), calls in jobs.items()
                if setup == arm and question in questions
            )
            produced = {
                question: origin
                for (question, setup), origin in completed.items()
                if setup == arm
            }
            if any(
                origin == "writer" and not jobs.get((question, arm))
                for question, origin in produced.items()
            ):
                writer_usd = None
            total = (
                _complete_sum((collection, planner_usd, writer_usd))
                if covering
                else None
            )
            finished.append(
                {
                    "plan": path.parent.name,
                    "arm": arm,
                    "finished_reports": len(produced),
                    "collection_usd": collection if covering else None,
                    "planner_usd": planner_usd if covering else None,
                    "writer_usd": writer_usd,
                    **(
                        {
                            "collection_reason": "ledger spend cannot be attributed to the selected cells"
                        }
                        if unattributed
                        else {}
                    ),
                    "usd_per_finished_report": total / len(produced)
                    if produced and total is not None
                    else None,
                }
            )
    models = {row["model"] for row in rows if row.get("model")}
    return {
        "cells": rows,
        "by_arm": totals,
        "finished_reports": finished,
        "native_attempt_basis": "latest saved attempt per cell",
        "native_rates": {
            model: _rates(table, model, on_date) for model in sorted(models)
        },
    }


def _band_label(row):
    if row.get("band") == "unknown":
        ratio = row.get("max_band_ratio")
        bound = (
            f"up to {ratio:g}× standard" if ratio is not None else "bound unavailable"
        )
        return f"band: unknown ({bound})"
    return row.get("band", "")


def _collection_markdown(collection):
    lines = [
        "",
        "## Collection",
        "",
        "API figures use recorded spend. Native harness figures price the latest saved attempt per cell at API list rates.",
        "",
        "| Setup | Collection USD | Basis |",
        "| --- | ---: | --- |",
    ]
    for arm, row in collection["by_arm"].items():
        lines.append(f"| {arm} | {money(row['usd'])} | {row['basis']} |")
    lines += [
        "",
        "| Setup | Question | Collection USD | Basis | Pricing band |",
        "| --- | --- | ---: | --- | --- |",
    ]
    for row in collection["cells"]:
        lines.append(
            f"| {row['arm']} | {row['question']} | {money(row['usd'])} | {row.get('reason', row['basis'])} | {_band_label(row)} |"
        )
    lines += [
        "",
        "## Cost per finished report",
        "",
        "Each rubric plan divides setup costs for its selected questions by the number of reports produced. Shared query planning is split equally across the cells that use it. API subset costs are unavailable when the ledger does not reconcile with the saved cells.",
        "",
        "| Plan | Setup | Reports | Collection | Query planner | Fixed writer | Cost per finished report |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in collection["finished_reports"]:
        amounts = " | ".join(
            money(row[field])
            for field in (
                "collection_usd",
                "planner_usd",
                "writer_usd",
                "usd_per_finished_report",
            )
        )
        lines.append(
            f"| {row['plan']} | {row['arm']} | {row['finished_reports']} | {amounts} |"
        )
    if not collection["finished_reports"]:
        lines += ["", "No finished report artifacts found."]
    return lines


def money(value):
    return "not available" if value is None else f"${value:,.6f}"


def _markdown(receipt):
    lines = [
        f"# Cost receipt for {receipt['run']}",
        "",
        "Grading and judging. Collection and report production are shown separately."
        if "collection" in receipt
        else SCOPE,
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
                f"{'Grading and judging' if 'collection' in receipt else 'Grading and rubric'} "
                f"{key.replace('_', ' ')} estimate is {value:.1f}% of the reference estimate.",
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
    bands = [
        (unit["unit_id"], band)
        for unit in receipt["units"]
        for band in unit.get("bands", ())
    ]
    if bands:
        lines += ["", "## Request pricing bands", ""]
        lines.extend(
            f"- `{uid}` {row['call_digest']} ({row['column']}) {_band_label(row)}."
            for uid, row in bands
        )
    if "collection" in receipt:
        lines.extend(_collection_markdown(receipt["collection"]))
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
    run_dir,
    *,
    reference_model=REFERENCE_MODEL,
    price_table=None,
    plan_prices=None,
    include_collection=False,
):
    table = load_price_table(price_table)
    units, gaps = _read_units(run_dir)
    if include_collection:
        units = [
            item for item in units if item[0] != "rubric" or item[2]["role"] != "writer"
        ]
    rows, rates, on_date = price_units(
        units,
        table,
        reference_model=reference_model,
        plans=_plan_prices(plan_prices),
        allow_standard_estimate=include_collection,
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
    if include_collection:
        receipt["scope"] = (
            "Grading and judging with separate collection and report production."
        )
        receipt["collection"] = _collection(run_dir, table, datetime.now(UTC).date())
    markdown = _markdown(receipt)
    write_report(report_directory(run_dir), "cost-receipt", receipt, markdown)
    return markdown
