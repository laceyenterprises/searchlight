"""Compare a pinned grading role against a reference and production re-runs."""

import random
import re
from collections import Counter, defaultdict
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory

import yaml

from ..cost_model import PriceTableError, load_price_table
from ..host import HostUnavailable
from ..judge_transport import DEFAULT_JUDGE_TIMEOUT_SECONDS, HarnessJudgeTransport
from ..kernel import (
    CommandKernel,
    HostKernel,
    KernelError,
    LocalKernel,
    PlannedUnit,
    run_units,
)
from ..kernel.contract import decode_json, read_file, validate, write_bundle
from ..kernel.local import _retry_host
from ..kernel.runner import code_ref, model_matches_pin
from ..kernel.submission import retry_internal_error
from ..retrieval_lane import wilson
from ..schema import SchemaError
from ..worker_classes import worker_class_sdk
from . import grade
from .catalog import InsightError, load_set
from .cost_receipt import (
    AMOUNTS,
    money,
    price_units,
    report_directory,
    summarize,
    write_report,
)
from .grade_units import (
    APP,
    OUTPUT,
    _encoded,
    _task_digest,
    extract_task_inputs,
    grading_unit,
)
from .run import _run_lock, read_cells, read_json, run_locks, write_json


@dataclass(frozen=True)
class Comparison:
    key: str
    inputs: dict
    production: dict | list
    findings: tuple = ()


def stratified_sample(cells, size, seed):
    """Balance the margins across arms and questions, with seeded tie breaks."""
    pool = sorted(cells)
    random.Random(seed).shuffle(pool)
    arms = Counter()
    questions = Counter()
    selected = []
    while pool and len(selected) < size:

        def priority(cell):
            qid, arm = cell
            return arms[arm] + questions[qid], max(arms[arm], questions[qid])

        qid, arm = cell = min(pool, key=priority)
        pool.remove(cell)
        selected.append(cell)
        arms[arm] += 1
        questions[qid] += 1
    return selected


def _comparisons(run_dir, manifest, method, iset, role):
    gdir = run_dir / "grading"
    cells = {}
    for path, record in read_cells(run_dir, manifest):
        qid, arm = record["question_id"], record["arm_id"]
        extract_path = gdir / "extract" / qid / path.name
        if (
            not extract_path.is_file()
            or record["status"] != "ok"
            or grade._lost_answer(record)
        ):
            continue
        extract = read_json(extract_path)
        digest, rendered, render_sha = grade._extract_input(record)
        if not grade._current_extract(extract, record, digest, render_sha):
            continue
        if role == "judge":
            cells[qid, arm] = record
            continue
        version = method.get("extraction_version", grade.EXTRACT_V1)
        profile = manifest["profiles"][arm].get("profile", {})
        if (
            version == grade.EXTRACT_V2
            and not record.get("kind")
            and profile.get("operation")
        ):
            record["kind"] = profile.get("kind") or (
                "results" if profile["operation"] == "search" else "answer"
            )
        inputs = extract_task_inputs(
            record,
            iset.question(qid)["text"],
            digest,
            rendered,
            version,
            method.get("extract_mode", "per-cell"),
        )
        cells[qid, arm] = Comparison(f"{qid}/{path.name}", inputs, extract["claims"])
    if role == "extractor":
        return cells

    claims = grade.load_claims(run_dir, current_cells=cells)
    support = grade.supported_claims(
        run_dir, claims, verify_version=method.get("verify_version")
    )
    candidates = {}
    for qid, qclaims in claims.items():
        cluster_path = gdir / "clusters" / f"{qid}.json"
        judge_path = gdir / "judge" / f"{qid}.json"
        if (
            qid in method.get("incomplete_questions", ())
            or not cluster_path.is_file()
            or not judge_path.is_file()
        ):
            continue
        cluster = read_json(cluster_path)
        if cluster.get("truncated") or cluster.get("digest") != grade._cluster_digest(
            qclaims
        ):
            continue
        judge = read_json(judge_path)
        findings = grade.judged_texts(cluster, qclaims, support, qid)
        if (
            grade.stale_valuation(judge, findings, iset)
            or findings.keys() != judge["values"].keys()
        ):
            continue
        inputs = {
            "findings": findings,
            "question": iset.question(qid)["text"],
            "context": iset.context,
            "baseline": iset.baseline,
            "seed": f"{method['seed']}:{qid}:value",
            "arm_ids": sorted(manifest["profiles"]),
        }
        credited = {
            c["id"]: c["arm_id"] for c in qclaims if support.get((qid, c["id"])) == 1
        }
        by_arm = defaultdict(list)
        for finding in cluster["clusters"]:
            if finding["id"] in findings:
                for arm in {credited[m] for m in finding["members"] if m in credited}:
                    by_arm[arm].append(finding["id"])
        for arm, ids in by_arm.items():
            candidates[qid, arm] = Comparison(
                qid, inputs, judge["values"], tuple(sorted(ids))
            )
    return candidates


def _production_units(run_dir, stage, tasks):
    root = run_dir / ".grade-units" / "grading"
    active_path = root / "replay-units.json"
    active = read_json(active_path).get(stage, {}) if active_path.is_file() else {}
    units_path = run_dir / "grading" / "units.json"
    receipts = read_json(units_path) if units_path.is_file() else {}
    matches = defaultdict(list)
    for path in sorted((root / "plans" / stage).glob("*.json")):
        row = receipts.get(path.stem, {})
        if row.get("status") != "succeeded":
            continue
        plan = read_json(path)
        for key in tasks.keys() & plan["tasks"].keys():
            if (
                active.get(key, path.stem) == path.stem
                and plan["tasks"][key] == tasks[key]
            ):
                # A saved unit allowed to change model may have actually used a new pin.
                pin = plan["unit"]["model"]
                if plan["unit"].get("allow_model_change"):
                    served = {call["model"] for call in row["usage"]}
                    changed = {
                        model for model in served if not model_matches_pin(pin, model)
                    }
                    if changed:
                        pin = next(iter(served)) if len(served) == 1 else None
                matches[key].append(
                    (pin, row.get("worker_class"), plan["call_timeout"])
                )
    return matches


def _native_class(model):
    if re.fullmatch(r"claude-[a-z0-9][a-z0-9.\-]*(?:\[1m\])?", model):
        return "claude-code"
    if re.fullmatch(r"(?:gpt-[a-z0-9][a-z0-9.\-]*|o[0-9](?:-[a-z0-9.\-]+)?)", model):
        return "codex"
    return None


def _resolve_class(name, model, kernel_kind, *, admission_can_validate=True):
    if name is None:
        name = _native_class(model)
        if name is None:
            raise InsightError("No Local worker class resolves for the reference model")
    if kernel_kind == "local" and name in HarnessJudgeTransport.SUPPORTED_HARNESSES:
        if _native_class(model) == name:
            return name
        raise InsightError("Worker class does not serve the requested model")
    try:
        facts = _retry_host(
            lambda: worker_class_sdk().resolve_worker_class(name, model=model)
        )
    except HostUnavailable:
        # A standalone Command kernel validates its own class pins at submit.
        if kernel_kind == "command" and admission_can_validate:
            return name
        raise InsightError(
            "Worker-class validation requires a configured class resolver"
        ) from None
    except (TimeoutError, ConnectionError):
        raise InsightError("Worker-class resolver temporarily unavailable") from None
    except (LookupError, ValueError):
        raise InsightError("Worker class does not serve the requested model") from None
    harness = facts.get("harness") if isinstance(facts, dict) else facts.harness
    if (
        kernel_kind == "local"
        and harness not in HarnessJudgeTransport.SUPPORTED_HARNESSES
    ):
        raise InsightError("Worker class does not provide a supported Local transport")
    return name


def _interval(count, n):
    return {
        "count": count,
        "n": n,
        "rate": count / n,
        "interval_95": list(wilson(count, n)),
    }


def _claim_set(claims):
    return {
        (" ".join(claim["text"].casefold().split()), claim.get("url") or "")
        for claim in claims
    }


def _difference(item, output):
    if item.findings:
        deltas = [
            output[key]["score"] - item.production[key]["score"]
            for key in item.findings
        ]
        return {
            "agrees": not any(deltas),
            "score_delta": mean(deltas),
            "distance": mean(map(abs, deltas)),
        }
    old, new = _claim_set(item.production), _claim_set(output["claims"])
    return {
        "agrees": old == new,
        "score_delta": len(new) - len(old),
        "distance": len(old ^ new),
    }


def _spot_receipt(unit, result):
    validate("result", result)
    return {
        **{
            key: result[key]
            for key in ("status", "reason", "attempt", "usage", "cost")
            if key in result
        },
        "role": unit["role"],
        "worker_class": result.get("worker_class") or unit["worker_classes"][0],
    }


def _regrade(kernel, out, app_job, ref, stage, tasks, routes):
    outputs, receipts = {}, {}
    source = app_job.rsplit(":", 1)[1]

    def save(unit, result):
        uid = unit["unit_id"]
        receipt = _spot_receipt(unit, result)
        write_json(out / f"{uid}.json", receipt, private=True, durable=True)
        receipts[uid] = receipt

    with TemporaryDirectory(prefix="work-", dir=out) as scratch:
        plans = []
        for key, inputs in tasks.items():
            model, worker, timeout = routes[key]
            payload = {
                "tasks": {key: inputs},
                "call_timeout": timeout,
                "spot_check_class": worker,
            }
            generation = 0
            while True:
                if generation:
                    payload["retry_generation"] = generation
                unit = grading_unit(
                    stage, app_job, ref, model, [worker], None, payload, 1800
                )
                uid = unit["unit_id"]
                receipt_path = out / f"{uid}.json"
                saved = read_json(receipt_path) if receipt_path.is_file() else None
                if saved is not None:
                    receipts[uid] = saved
                    values_path = out / f"{uid}.values.json"
                    if saved["status"] == "succeeded" and values_path.is_file():
                        outputs.update(read_json(values_path))
                        break
                root = Path(scratch) / uid
                root.mkdir(mode=0o700)
                try:
                    state = retry_internal_error(kernel.observe, APP, uid)
                except KernelError as exc:
                    if exc.code != "unknown_unit":
                        raise
                    if saved is not None:
                        # Local state is process-scoped. Preserve its receipt
                        # under the previous ID when starting fresh.
                        generation += 1
                        continue
                    state = None
                retry = None
                if state and state["status"] in {"failed", "cancelled"}:
                    try:
                        result = retry_internal_error(
                            kernel.collect, APP, uid, root / "prior"
                        )
                    except KernelError as exc:
                        if exc.code != "result_unavailable":
                            raise
                        if state.get("reason") == "grading_reply_unusable":
                            generation += 1
                            continue
                        # Keep any saved receipt until the retry returns usage.
                    else:
                        if (result["attempt"], result["status"]) != (
                            state["attempt"],
                            state["status"],
                        ):
                            raise InsightError(
                                f"Spot-check unit {uid} changed during resume"
                            )
                        save(unit, result)
                        if result.get("reason") == "grading_reply_unusable" or (
                            result.get("reason") == "deadline_exceeded"
                            and any(
                                row.get("error") == "timed_out"
                                for row in result["checkpoint"].values()
                            )
                        ):
                            generation += 1
                            continue
                    retry = state["attempt"]
                bundle = root / "bundle"
                write_bundle(bundle, unit, {"grade.json": _encoded(payload)})
                plans.append(
                    PlannedUnit(
                        unit, bundle, root / "out", retry, None if retry else state
                    )
                )
                break

        failures = []
        if plans:
            for item, result in run_units(kernel, APP, plans):
                uid = item.unit["unit_id"]
                save(item.unit, result)
                if result["status"] != "succeeded" or result["outputs"] != [OUTPUT]:
                    reason = result.get("reason") or (
                        "missing output" if result["status"] == "succeeded" else result["status"]
                    )
                    failures.append(f"{uid}: {reason}")
                    continue
                values = decode_json(read_file(item.out_dir, OUTPUT))["values"]
                write_json(
                    out / f"{uid}.values.json", values, private=True, durable=True
                )
                outputs.update(values)
        if failures or outputs.keys() != tasks.keys():
            detail = "; ".join(failures) if failures else "missing sample outputs"
            raise InsightError(
                f"Spot-check units did not complete the sample ({detail}). Rerun the same command to retry."
            )
    return outputs, [(source, uid, receipt) for uid, receipt in receipts.items()]


def _markdown(report):
    def rate(label, value):
        if value is None:
            return f"{label} not available."
        low, high = value["interval_95"]
        return (
            f"{label} {value['rate']:.1%} ({value['count']}/{value['n']}). "
            f"95% Wilson interval {low:.1%}–{high:.1%}."
        )

    scores = report["scores"]
    within = report["within_noise"]
    return "\n".join(
        [
            f"# Reference spot check for {report['run']}",
            "",
            f"Sampled {len(report['cells'])} of {report['eligible_cells']} eligible cells by arm and question "
            f"(seed {report['seed']}). Reference model `{report['reference_model']}` in the `{report['role']}` role.",
            "",
            report["metric"],
            "",
            rate("Verdict agreement with production", report["agreement"]),
            "",
            f"Mean signed score difference {scores['mean_delta']:+.3f}. "
            + (
                f"Mean disagreement distance {scores['mean_disagreement_distance']:.3f}."
                if scores["mean_disagreement_distance"] is not None
                else "No disagreements."
            ),
            "",
            rate("Production re-run disagreement", report["production_noise"]),
            "",
            (
                "Disagreements within observed cell-level re-run noise are not available."
                if within is None
                else f"{within['count']} of {within['disagreements']} disagreements were within observed cell-level re-run noise."
            ),
            "",
            "Intervals are descriptive. Cells sharing a question and repeated observations of a cell may be dependent.",
            "",
            "## Spot-check cost",
            "",
            "| Work | Billed | Amortized estimate | List equivalent estimate |",
            "| --- | ---: | ---: | ---: |",
            *(
                f"| {label} | "
                + " | ".join(money(cost[f"{key}_usd"]) for key in AMOUNTS[:-1])
                + " |"
                for label, cost in report["cost"].items()
            ),
            "",
            "Pricing provenance and any unpriced calls are in the JSON report.",
            "",
        ]
    )


def spot_check(
    run_dir,
    *,
    reference_model,
    sample,
    role="judge",
    seed=0,
    kernel_kind="local",
    kernel_command=None,
    reference_worker_class=None,
    noise_reruns=1,
    production_worker_class=None,
    set_root=None,
):
    if sample < 1 or noise_reruns < 0:
        raise InsightError(
            "--sample must be positive and --noise-reruns must be nonnegative"
        )
    if kernel_kind != "local" and not reference_worker_class:
        raise InsightError(
            "--reference-worker-class is required with Host and Command kernels"
        )
    if kernel_kind != "command" and kernel_command is not None:
        raise InsightError("--kernel-command requires --kernel command")
    if kernel_kind == "command" and not (kernel_command and kernel_command.strip()):
        raise InsightError("--kernel-command is required with --kernel command")
    if not reference_model.strip():
        raise InsightError("--reference-model requires a nonempty model pin")
    reference_worker = _resolve_class(
        reference_worker_class, reference_model, kernel_kind
    )
    stage = "value" if role == "judge" else "extract"
    with run_locks(run_dir, None, wait_seconds=0):
        manifest = read_json(run_dir / "manifest.json")
        method_path = run_dir / "grading" / "grading.json"
        if not method_path.is_file():
            raise InsightError("Run insight grade before running a spot check")
        method = read_json(method_path)
        iset = load_set(manifest["set_id"], set_root)
        if iset.sha256 != manifest["set_sha256"]:
            raise InsightError("Spot checks require the question set pinned by the run")
        candidates = _comparisons(run_dir, manifest, method, iset, role)
        selected = stratified_sample(candidates, sample, seed)
        if not selected:
            raise InsightError(
                "No cells have current production verdicts for this role"
            )
        tasks = {candidates[cell].key: candidates[cell].inputs for cell in selected}
        origin = _production_units(run_dir, stage, tasks)
    # Validate every route before submitting the first model unit.
    reference, production = {}, {}
    checked = set()
    fallback_pin = (
        method.get("worker_class_roles", {}).get(role, {}).get("model")
        or method.get("requests", {}).get(role, {}).get("model")
        or method.get(role, {}).get("model")
    )
    for key in tasks:
        matches = origin[key] or [(fallback_pin, None, DEFAULT_JUDGE_TIMEOUT_SECONDS)]
        timeout = matches[0][2]
        reference[key] = reference_model, reference_worker, timeout
        if not noise_reruns and production_worker_class is None:
            continue
        routes = {
            (model, production_worker_class or worker) for model, worker, _ in matches
        }
        if len(routes) != 1:
            raise InsightError(
                "Cannot identify a single production route for a sampled task. Supply --production-worker-class if only the class differs."
            )
        pin, worker = routes.pop()
        if not pin or pin == "harness default":
            raise InsightError(
                "Production re-runs require a recorded production model pin"
            )
        if worker is None:
            raise InsightError(
                "--production-worker-class is required when a sampled unit has no recorded class"
            )
        if (worker, pin) not in checked:
            _resolve_class(
                worker, pin, kernel_kind, admission_can_validate=bool(noise_reruns)
            )
            checked.add((worker, pin))
        production[key] = pin, worker, timeout
    ref = code_ref()
    if not ref:
        raise InsightError("Could not resolve this checkout's work-unit code ref")
    try:
        price_table = load_price_table()
    except (OSError, PriceTableError, yaml.YAMLError) as exc:
        detail = str(exc) if isinstance(exc, PriceTableError) else type(exc).__name__
        raise SchemaError(f"Could not load spot-check prices ({detail})") from None
    kernel = (
        LocalKernel()
        if kernel_kind == "local"
        else HostKernel()
        if kernel_kind == "host"
        else CommandKernel(kernel_command or "")
    )
    run_name = run_dir.resolve().name
    job = f"{run_name}:spot-check:{seed}"
    experiment = _task_digest(
        [role, seed, selected, tasks, reference, production, noise_reruns]
    )
    with kernel if kernel_kind == "local" else nullcontext(kernel):
        out = report_directory(
            run_dir, "spot-check", f"{role}-{seed}-{experiment[:16]}"
        )
        with _run_lock(out):
            ref_values, receipts = _regrade(
                kernel, out, f"{job}:ref", ref, stage, tasks, reference
            )
            noise_values = []
            for index in range(1, noise_reruns + 1):
                values, extra = _regrade(
                    kernel, out, f"{job}:noise-{index}", ref, stage, tasks, production
                )
                receipts.extend(extra)
                noise_values.append(values)
    cells = []
    for qid, arm in selected:
        item = candidates[qid, arm]
        comparison = _difference(item, ref_values[item.key])
        noise = [_difference(item, values[item.key]) for values in noise_values]
        cells.append(
            {
                "question": qid,
                "arm": arm,
                "reference": comparison,
                "noise": noise,
                "within_noise": (
                    any(
                        not row["agrees"] and row["distance"] >= comparison["distance"]
                        for row in noise
                    )
                    if noise and not comparison["agrees"]
                    else None
                ),
            }
        )
    disagreements = [cell for cell in cells if not cell["reference"]["agrees"]]
    noise = [row for cell in cells for row in cell["noise"]]
    costs, rates, on_date = price_units(receipts, price_table)
    report = {
        "run": run_name,
        "role": role,
        "seed": seed,
        "reference_model": reference_model,
        "requested_sample": sample,
        "eligible_cells": len(candidates),
        "cells": cells,
        "metric": (
            "Judge verdicts agree when every credited finding has the same 0–3 score. "
            "Clustering and evidence support are held fixed. Score differences are averaged per cell."
            if role == "judge"
            else "Extractor verdicts agree when the normalized claim-text and source-URL sets match. "
            "The score is distinct claim count. Disagreement distance counts added and removed claims."
        ),
        "agreement": _interval(len(cells) - len(disagreements), len(cells)),
        "scores": {
            "mean_delta": mean(cell["reference"]["score_delta"] for cell in cells),
            "mean_disagreement_distance": mean(
                cell["reference"]["distance"] for cell in disagreements
            )
            if disagreements
            else None,
        },
        "noise_reruns": noise_reruns,
        "production_noise": _interval(
            sum(not row["agrees"] for row in noise), len(noise)
        )
        if noise
        else None,
        "within_noise": {
            "count": sum(bool(cell["within_noise"]) for cell in disagreements),
            "disagreements": len(disagreements),
        }
        if noise
        else None,
        "cost": {
            "Reference": summarize([row for row in costs if row["source"] == "ref"]),
            "Noise re-runs": summarize(
                [row for row in costs if row["source"] != "ref"],
                empty_is_zero=not noise_reruns,
            ),
            "Total": summarize(costs),
        },
        "pricing_date": on_date,
        "rates": rates,
        "unit_costs": costs,
    }
    markdown = _markdown(report)
    write_report(out, "spot-check", report, markdown)
    return markdown
