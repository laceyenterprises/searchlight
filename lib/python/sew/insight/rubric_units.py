"""Submit pending report-rubric calls and retain cumulative usage per unit."""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from shutil import rmtree
from types import SimpleNamespace
from uuid import uuid4

from ..cost_model import load_price_table
from ..judge import BlindingError
from ..judge_transport import JudgeTransportError
from ..kernel import Kernel, KernelError, PlannedUnit, run_units, unit_id
from ..kernel.contract import (
    CONTRACT,
    MAX_BUNDLE_BYTES,
    TERMINAL,
    decode_json,
    read_file,
    validate,
    write_bundle,
)
from ..kernel.runner import RunnerStop, call_digest, code_ref, execute_program
from ..kernel.submission import retry_internal_error
from . import grade, rubric
from .catalog import InsightError
from .rubric_reports import Blinding
from .run import read_json, write_json

APP = "searchlight"
INPUT = "rubric.json"
OUTPUT = "rubric-replies.json"
BATCH_SIZE = 4
# Mirrors the host default in agent-os app_unit_host.py:79.
MAX_DEADLINE_SECONDS = 3600
ROLES = {"writer": "writer", "primary": "judge", "agreement": "agreement"}


class RubricDeadlineError(InsightError):
    """A single rubric task cannot fit within the unit deadline cap."""


def _calls_per_task(stage):
    per_task = grade.ASK_REPLY_ATTEMPTS + grade.ASK_HARNESS_RETRIES
    if stage == "claim_inventory":
        per_task += rubric.CLAIM_REPAIR_TURNS
    return per_task


@dataclass(frozen=True)
class RubricKernel:
    kernel: Kernel
    harnesses: dict
    call_timeout: float

    def __post_init__(self):
        if not math.isfinite(self.call_timeout) or self.call_timeout <= 0:
            raise InsightError("Rubric call timeout must be positive and finite")
        # Check the most expensive stage before any earlier stage submits work.
        per_task = _calls_per_task("claim_inventory")
        if self.call_timeout * per_task > MAX_DEADLINE_SECONDS:
            raise RubricDeadlineError(
                f"Rubric call timeout of {self.call_timeout} seconds with "
                f"{per_task} calls per task exceeds the {MAX_DEADLINE_SECONDS}-second "
                "unit deadline cap"
            )


def _encoded(value):
    # Keep payload field order for validators and transports that use it.
    return json.dumps(value, separators=(",", ":"), allow_nan=False).encode()


def run_rubric_tasks(unit, attempt, inputs, out, checkpoint, usage, model, **execution):
    stage = unit["stage"].removeprefix("rubric-")
    allowed = {
        "write": {"writer"},
        "claim_inventory": {"judge"},
        "coverage": {"judge", "agreement"},
        "verify": {"judge", "agreement"},
        "pairwise": {"judge", "agreement"},
    }
    if unit["role"] not in allowed.get(stage, ()) or not unit["stage"].startswith(
        "rubric-"
    ):
        raise ValueError("invalid rubric bundle")

    def program(call):
        def run_task(task):
            index = 0
            last_reply = None
            key, payload = task["key"], task["payload"]

            def invoke(request):
                nonlocal index, last_reply
                if stage != "write":
                    grade.assert_blind(request, inputs["arm_ids"])
                digest = call_digest(index, {"call_key": key, "payload": request})
                index += 1
                reply = call(digest, request)
                if reply["error"] is not None:
                    raise JudgeTransportError(reply["error"], retryable_reply=True)
                last_reply = reply["value"]
                return last_reply

            try:
                if stage == "claim_inventory":
                    _, turns = rubric._inventory(
                        lambda _check, _metadata: invoke,
                        payload,
                        Blinding.from_repair_rules(
                            inputs["repair_rules"][task["rules"]]
                        ),
                    )
                    return {"reply": last_reply, "repair_turns": turns}
                grade._ask(invoke, payload, rubric._check(stage, payload))
                return {"reply": last_reply}
            except BlindingError:
                raise RunnerStop("failed", "rubric_blinding_failed") from None
            except InsightError:
                # Other calls in this batch can still publish usable replies.
                return None

        return {task["key"]: run_task(task) for task in inputs["tasks"]}

    return execute_program(
        unit,
        attempt,
        out,
        checkpoint,
        usage,
        lambda payload, tokens, seconds: model(
            payload, tokens, min(seconds, inputs["call_timeout"])
        ),
        program,
        OUTPUT,
        reply_envelope=True,
        **execution,
    )


class RubricMeter:
    def __init__(self, schedule, previous, persist):
        self.schedule = schedule
        self.persist = persist
        self.prices = load_price_table()
        self.units = schedule["units"] = previous.get("units", {})
        self.legacy_unmetered = previous.get("rubric_cost", {}).get(
            "legacy_unmetered", False
        )
        self._sibling_local_units = None
        self._rebuild()

    def reuse(self, path, saved):
        if self.legacy_unmetered or saved.get("metered") is True:
            return
        # Local receipts also identify metered replies written before the marker.
        uid = f"local-{path.stem}"
        if uid in self.units:
            return
        if self._sibling_local_units is None:
            self._sibling_local_units = set()
            for plan in path.parent.parent.glob("*/schedule.json"):
                if plan.is_symlink() or plan.parent.is_symlink():
                    continue
                try:
                    saved_plan = read_json(plan)
                except (OSError, ValueError):
                    continue
                units = (
                    saved_plan.get("units") if isinstance(saved_plan, dict) else None
                )
                if isinstance(units, dict):
                    self._sibling_local_units.update(units)
        if uid in self._sibling_local_units:
            return
        self.legacy_unmetered = self.meter["legacy_unmetered"] = True
        self.persist()

    def _rebuild(self):
        self.schedule.pop("rubric_cost", None)
        self.meter = grade._grade_meter(
            self.schedule, ROLES.values(), key="rubric_cost"
        )
        self.meter["legacy_unmetered"] = self.legacy_unmetered
        for receipt in self.units.values():
            self._count(receipt, receipt["usage"], receipt.get("unmeasured_calls", 0))

    def _count(self, receipt, rows, unmeasured):
        meter = self.meter["by_role"][receipt["role"]]
        meter["calls"] += unmeasured
        meter["unpriced_calls"] += unmeasured
        for row in rows:
            usage = {
                "input": row["tokens_in"] - row["tokens_cached"],
                "cached_input": row["tokens_cached"],
                "output": row["tokens_out"],
                "reasoning": 0,
            }
            if row["tokens_cache_write"] is not None:
                usage["cache_write"] = row["tokens_cache_write"]
            grade._meter_call(
                meter, SimpleNamespace(usage=usage, model_id=row["model"]), self.prices
            )

    def save(self, uid, receipt):
        previous = self.units.get(uid, {})
        if receipt == previous or receipt.get("attempt", 1) < previous.get(
            "attempt", 1
        ):
            return
        self.units[uid] = receipt
        previous_rows = previous.get("usage", [])
        extra_unmeasured = receipt.get("unmeasured_calls", 0) - previous.get(
            "unmeasured_calls", 0
        )
        if (
            receipt["usage"][: len(previous_rows)] == previous_rows
            and extra_unmeasured >= 0
        ):
            self._count(
                receipt, receipt["usage"][len(previous_rows) :], extra_unmeasured
            )
        else:
            self._rebuild()
        self.persist()

    def local(
        self, key, role, stage, model, measured, attempts, *, model_pin, job=None
    ):
        if not attempts:
            return
        uid = f"local-{key}"
        previous = self.units.get(uid, {})
        rows = list(previous.get("usage", []))
        unknown = previous.get("unmeasured_calls", 0)
        for usage, served, basis, cache_write in measured:
            if not usage or not {"input", "output"} <= usage.keys():
                continue
            cached = usage.get("cached_input", 0)
            rows.append(
                {
                    "call_digest": call_digest(len(rows) + unknown, {"key": key}),
                    "model": served or model_pin,
                    "tokens_in": usage["input"] + cached,
                    "tokens_out": usage["output"] + usage.get("reasoning", 0),
                    "tokens_cached": cached,
                    "tokens_cache_write": cache_write,
                    "billing_basis": basis,
                }
            )
        worker_class = getattr(model, "worker_class", None)
        self.save(
            uid,
            {
                "stage": stage,
                **(
                    {"writer_job": list(job)}
                    if role == "writer" and job is not None
                    else {}
                ),
                "role": ROLES[role],
                "kernel": {"name": "Local", "version": "1"},
                "worker_class": worker_class,
                "usage": rows,
                "unmeasured_calls": unknown
                + max(0, attempts - (len(rows) - len(previous.get("usage", [])))),
            },
        )


class RubricUnits:
    def __init__(
        self, config, roles, run_dir, checkpoint, schedule, pins, save, arm_ids, meter
    ):
        self.config = config
        self.kernel = config.kernel
        self.roles = roles
        self.checkpoint = checkpoint
        self.schedule = schedule
        self.pins = pins
        self.save = save
        self.arm_ids = arm_ids
        self.meter = meter
        self.used_roles = set()
        parent = rubric._safe_directory(
            run_dir.resolve() / ".rubric-units", create=True, private=True
        )
        self.root = rubric._safe_directory(
            parent / schedule["plan_id"], create=True, private=True
        )
        job_file = self.root / "job.json"
        if not job_file.is_file():
            write_json(
                job_file,
                f"{run_dir.name}:rubric:{uuid4().hex}",
                private=True,
                durable=True,
            )
        self.job = read_json(job_file)
        self.ref = code_ref()
        if not self.ref:
            raise InsightError("Could not resolve this checkout's work-unit code ref")

    def _receipt(self, item, result, unusable=(), *, tasks=None):
        validate("result", result)
        unit = item.unit
        previous = self.meter.units.get(unit["unit_id"], {})
        writer_jobs = dict(previous.get("writer_jobs", {}))
        writer_keys = dict(previous.get("writer_keys", {}))
        if unit["stage"] == "rubric-write" and tasks:
            used = {row["call_digest"] for row in result["usage"]}
            for key, task in tasks.items():
                for index in range(_calls_per_task("write")):
                    digest = call_digest(
                        index, {"call_key": key, "payload": task.payload}
                    )
                    if digest in used:
                        writer_jobs[digest] = list(task.job)
                        writer_keys[digest] = key
        self.meter.save(
            unit["unit_id"],
            {
                "stage": unit["stage"].removeprefix("rubric-"),
                "role": unit["role"],
                "worker_classes": unit["worker_classes"],
                "worker_class": result.get("worker_class"),
                **{
                    key: result[key]
                    for key in (
                        "kernel",
                        "usage",
                        "cost",
                        "status",
                        "attempt",
                        "reason",
                    )
                    if key in result
                },
                **({"unusable_calls": sorted(unusable)} if unusable else {}),
                **(
                    {"writer_jobs": writer_jobs, "writer_keys": writer_keys}
                    if writer_jobs
                    else {}
                ),
            },
        )

    def _budget(self, stage, count):
        calls = count * _calls_per_task(stage)
        return {
            "max_calls": calls,
            "max_tokens": 10_000_000,
            "deadline_seconds": max(1800, math.ceil(self.config.call_timeout * calls)),
        }

    def _plan(self, role, stage, tasks, generations):
        size = min(BATCH_SIZE, len(tasks))
        while size > 1 and self._budget(stage, size)["deadline_seconds"] > MAX_DEADLINE_SECONDS:
            size -= 1
        if size == 1 and self._budget(stage, size)["deadline_seconds"] > MAX_DEADLINE_SECONDS:
            raise RubricDeadlineError(
                f"A single {stage} task exceeds the {MAX_DEADLINE_SECONDS}-second "
                "unit deadline cap"
            )
        for start in range(0, len(tasks), size):
            yield from self._plan_chunk(
                role, stage, tasks[start : start + size], generations
            )

    def _plan_chunk(self, role, stage, tasks, generations):
        config = self.roles[role]
        reason = config.model_change_reason
        rules = {}
        entries = []
        for key, task in tasks:
            entry = {"key": key, "payload": task.payload}
            if task.blind is not None:
                rule = task.blind.repair_rules()
                entry["rules"] = rubric.sha(rule)
                rules[entry["rules"]] = rule
            entries.append(entry)
        inputs = {
            "call_timeout": self.config.call_timeout,
            "harness": self.pins[role]["harness"],
            "arm_ids": self.arm_ids,
            "tasks": entries,
            "repair_rules": rules,
            "generation": max(generations[key] for key, _ in tasks),
        }
        unit = {
            "contract": CONTRACT,
            "app": APP,
            "job": self.job,
            "command": "insight-unit",
            "code_ref": self.ref,
            "role": ROLES[role],
            "stage": f"rubric-{stage}",
            "model": config.model,
            "allow_model_change": reason is not None,
            "model_change_reason": reason,
            "worker_classes": list(config.candidates),
            "budget": self._budget(stage, len(tasks)),
        }
        # A retired unit can still exist in the kernel if settings cycle back.
        while True:
            content = _encoded(inputs)
            unit["bundle"] = {
                "files": [
                    {"path": INPUT, "sha256": hashlib.sha256(content).hexdigest()}
                ]
            }
            unit["unit_id"] = unit_id(unit)
            if unit["unit_id"] not in self.meter.units:
                break
            inputs["generation"] += 1
        if len(content) > MAX_BUNDLE_BYTES:
            if len(tasks) == 1:
                raise InsightError("Rubric call exceeds the work-unit bundle limit")
            split = len(tasks) // 2
            yield from self._plan_chunk(role, stage, tasks[:split], generations)
            yield from self._plan_chunk(role, stage, tasks[split:], generations)
            return
        root = self.root / unit["unit_id"]
        write_bundle(root / "bundle", unit, {INPUT: content})
        yield PlannedUnit(unit, root / "bundle", root / "out"), dict(tasks)

    def _plans(self, pending):
        generations = Counter(
            key
            for receipt in self.meter.units.values()
            for key in receipt.get("unusable_calls", ())
        )
        # Reattach live and successful batches before allowing terminal retries
        # to claim keys. Failed batches can overlap a replacement on older runs.
        requested = pending.copy()
        failed = []
        for bundle in sorted(self.root.glob("*/bundle")):
            unit_path, input_path = bundle / "unit.json", bundle / "files" / INPUT
            if not unit_path.is_file() or not input_path.is_file():
                continue
            unit = read_json(unit_path)
            uid = unit["unit_id"]
            receipt = self.meter.units.get(uid, {})
            inputs = read_json(input_path)
            keys = {row["key"] for row in inputs["tasks"]}
            wanted = (keys & requested.keys()) - set(receipt.get("unusable_calls", ()))
            if not wanted:
                continue
            try:
                state = retry_internal_error(self.kernel.observe, APP, uid)
            except KernelError as exc:
                if exc.code != "unknown_unit":
                    raise
                if uid not in self.meter.units:
                    rmtree(bundle.parent)
                continue
            out = bundle.parent / "out"
            if state["status"] in {"failed", "cancelled"}:
                previous = retry_internal_error(self.kernel.collect, APP, uid, out)
                item = PlannedUnit(unit, bundle, out)
                if (previous["attempt"], previous["status"]) != (
                    state["attempt"],
                    state["status"],
                ):
                    raise InsightError(
                        "Rubric unit changed during resume. Repeat the command to collect its latest attempt."
                    )
                self._receipt(
                    item, previous, tasks={key: requested[key] for key in wanted}
                )
                failed.append((item, inputs, wanted, state["attempt"]))
                continue
            wanted &= pending.keys()
            if not wanted:
                continue
            config = self.roles[pending[min(wanted)].role]
            if (
                state["status"] not in TERMINAL
                and unit["model_change_reason"] != config.model_change_reason
            ):
                raise InsightError(
                    "Resume the pending rubric unit with its original model-change settings"
                )
            yield (
                PlannedUnit(unit, bundle, out, observed=state),
                {key: pending.pop(key) for key in sorted(wanted)},
            )
        for item, inputs, wanted, attempt in failed:
            unit = item.unit
            config = self.roles[requested[min(wanted)].role]
            if (
                not wanted <= pending.keys()
                or unit["code_ref"] != self.ref
                or inputs["call_timeout"] != self.config.call_timeout
                or unit["model_change_reason"] != config.model_change_reason
            ):
                rmtree(item.bundle_dir.parent)
                continue
            unit["worker_classes"] = list(config.candidates)
            stage = unit["stage"].removeprefix("rubric-")
            budget = self._budget(stage, len(inputs["tasks"]))
            if budget["max_calls"] > unit["budget"]["max_calls"]:
                unit["budget"] = budget
            if unit["budget"]["deadline_seconds"] > MAX_DEADLINE_SECONDS:
                rmtree(item.bundle_dir.parent)
                continue
            input_path = item.bundle_dir / "files" / INPUT
            write_bundle(item.bundle_dir, unit, {INPUT: input_path.read_bytes()})
            yield (
                PlannedUnit(unit, item.bundle_dir, item.out_dir, attempt),
                {key: pending.pop(key) for key in sorted(wanted)},
            )
        groups = defaultdict(list)
        for key, task in pending.items():
            groups[task.role, task.stage].append((key, task))
        for (role, stage), tasks in groups.items():
            yield from self._plan(role, stage, tasks, generations)

    def batch(self, tasks):
        ordered = [(task.key(self.pins[task.role]), task) for task in tasks]
        pending = {
            key: task
            for key, task in ordered
            if not (self.checkpoint / f"{key}.json").is_file()
        }
        if pending:
            plans = list(self._plans(pending))
            plans.sort(
                key=lambda plan: (
                    not (
                        plan[0].observed and plan[0].observed["status"] not in TERMINAL
                    )
                )
            )
            by_id = {item.unit["unit_id"]: tasks for item, tasks in plans}
            errors = []
            for item, result in run_units(
                self.kernel,
                APP,
                (item for item, _ in plans),
                on_checkpoint=lambda item, result: self._receipt(
                    item, result, tasks=by_id[item.unit["unit_id"]]
                ),
            ):
                uid = item.unit["unit_id"]
                if result["status"] != "succeeded":
                    self._receipt(item, result, tasks=by_id[uid])
                    errors.append(
                        f"rubric unit {uid}: {result.get('reason', result['status'])}"
                    )
                    continue
                validate("result", result)
                tasks = by_id[uid]
                try:
                    if result["outputs"] != [OUTPUT]:
                        raise InsightError("Rubric unit did not return its replies")
                    try:
                        entries = decode_json(read_file(item.out_dir, OUTPUT))
                    except (OSError, ValueError):
                        raise InsightError(
                            "Rubric unit reply file is unreadable"
                        ) from None
                    original = {
                        task["key"]
                        for task in read_json(item.bundle_dir / "files" / INPUT)[
                            "tasks"
                        ]
                    }
                    if not isinstance(entries, dict) or entries.keys() != original:
                        raise InsightError(
                            "Rubric unit returned replies for different inputs"
                        )
                except InsightError as exc:
                    self._receipt(item, result, tasks, tasks=tasks)
                    rmtree(item.bundle_dir.parent)
                    errors.append(str(exc))
                    continue
                unusable = set(self.meter.units.get(uid, {}).get("unusable_calls", ()))
                unusable.update(key for key, row in entries.items() if row is None)
                self._receipt(item, result, unusable, tasks=tasks)
                for key, task in tasks.items():
                    row = entries[key]
                    if row is None:
                        errors.append(
                            f"model reply unusable (stage {task.stage}, question {task.job[0]})"
                        )
                        continue
                    inventory = task.stage == "claim_inventory"
                    fields = {"reply", "repair_turns"} if inventory else {"reply"}
                    try:
                        if not isinstance(row, dict) or row.keys() != fields:
                            raise ValueError("malformed reply record")
                        turns = row.get("repair_turns", 0)
                        if (
                            type(turns) is not int
                            or not 0 <= turns <= rubric.CLAIM_REPAIR_TURNS
                        ):
                            raise ValueError("invalid repair count")
                        task.read_reply(row["reply"], turns)
                    except grade._REPLY_ERRORS:
                        unusable.add(key)
                        errors.append(
                            f"model reply unusable (stage {task.stage}, question {task.job[0]})"
                        )
                        continue
                    self.used_roles.add(task.role)
                    self.save(
                        self.checkpoint / f"{key}.json",
                        {
                            "role": task.role,
                            "stage": task.stage,
                            "job": task.job,
                            "model": rubric._role_identity(self.schedule, task.role),
                            "input_sha256": key,
                            "metered": True,
                            **row,
                        },
                    )
                self._receipt(item, result, unusable, tasks=tasks)
                rmtree(item.bundle_dir.parent)
            if errors:
                raise InsightError(errors[0])
        for key, task in ordered:
            path = self.checkpoint / f"{key}.json"
            row = read_json(path)
            self.meter.reuse(path, row)
            yield task.read_reply(row["reply"], row.get("repair_turns", 0))
