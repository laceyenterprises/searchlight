"""Plan, run and collect the model work of Insight grading stages."""

from __future__ import annotations

import copy
import hashlib
import math
import random
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from shutil import rmtree
from threading import Lock
from types import SimpleNamespace
from uuid import uuid4

from ..judge import BlindingError
from ..judge_transport import DEFAULT_JUDGE_TIMEOUT_SECONDS, JudgeTransportError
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
from .catalog import InsightError
from .run import json_text, read_json, write_json

APP = "searchlight"
OUTPUT = "grade-results.json"
ROLES = {
    "extract": "extractor",
    "cluster": "judge",
    "verify": "judge",
    "value": "judge",
}


def _encoded(value):
    return json_text(value).encode("utf-8")


def _task_digest(task):
    return hashlib.sha256(_encoded(task)).hexdigest()


def run_grading_tasks(
    unit, attempt, inputs, out, checkpoint, usage, model, **execution
):
    from . import answers, grade

    stage = unit["stage"]
    timeout, tasks = inputs["call_timeout"], inputs["tasks"]
    if (
        stage not in ROLES
        or unit["role"] != ROLES[stage]
        or not isinstance(tasks, dict)
    ):
        raise ValueError("invalid grading bundle")

    def program(call):
        digests = {}

        def execute(key, original):
            config = copy.deepcopy(original)
            config.pop("input_digest", None)
            scope = [stage, key, _task_digest(original)]
            index = 0
            raw = []
            calls = digests[key] = []

            def invoke(payload):
                nonlocal index
                digest = call_digest(index, {"scope": scope, "payload": payload})
                index += 1
                calls.append(digest)
                reply = call(digest, payload)
                if stage == "extract":
                    raw.extend(
                        {
                            "sources": [s["n"] for s in payload["sources"]],
                            "reply": value,
                        }
                        for value in (
                            reply["raw"]
                            or ([reply["value"]] if reply["error"] is None else [])
                        )
                    )
                return reply

            def model(payload):
                reply = invoke(payload)
                if stage == "extract" and reply["error"] == "response_not_json":
                    reply = invoke(payload)
                if reply["error"] is not None:
                    raise JudgeTransportError(reply["error"], retryable_reply=True)
                return reply["value"]

            if stage == "extract":
                rendered = config.pop("rendered")
                if rendered is not None:
                    config["record"]["_rendered_answer"] = answers.RenderedAnswer(
                        *rendered
                    )
                claims = grade.extract_cell(model, **config)
                return {"claims": claims, "attempts": raw}
            rng = random.Random(config.pop("seed"))
            if stage == "cluster":
                latest = {}

                def record(stats):
                    latest.clear()
                    latest.update(stats)

                grade.cluster_claims(model, rng=rng, record_progress=record, **config)
                return latest
            if stage == "verify":
                if not config.pop("captured"):
                    return dict.fromkeys(config["texts"])
                return grade.verify_page(model, rng=rng, **config)
            if not config["findings"]:
                return {}
            return grade.value_findings(model, rng=rng, **config)

        try:
            values = {key: execute(key, task) for key, task in tasks.items()}
            return {"values": values, "call_digests": digests}
        except BlindingError:
            raise RunnerStop("failed", "grading_blinding_error") from None
        except JudgeTransportError as exc:
            reason = (
                "deadline_exceeded"
                if str(exc) == "timed_out"
                else "grading_reply_unusable"
            )
            raise RunnerStop("failed", reason) from None
        except (InsightError, KeyError, TypeError, ValueError):
            raise RunnerStop("failed", "grading_reply_unusable") from None

    return execute_program(
        unit,
        attempt,
        out,
        checkpoint,
        usage,
        lambda payload, tokens, seconds: model(payload, tokens, min(seconds, timeout)),
        program,
        OUTPUT,
        cumulative_calls=True,
        reply_envelope=True,
        **execution,
    )


@dataclass(frozen=True)
class GradeTask:
    inputs: dict
    merge: Callable


@dataclass(frozen=True)
class GradeKernel:
    kernel: Kernel
    roles: dict
    unit_size: int = 4
    save_checkpoints: bool = False
    descriptors: tuple[dict, dict] | None = None
    deadline_seconds: int = 1800
    call_timeout: float = DEFAULT_JUDGE_TIMEOUT_SECONDS
    evidence_date: date | None = None

    def __post_init__(self):
        if self.unit_size < 1:
            raise InsightError("--unit-size must be positive")
        if (
            not math.isfinite(self.call_timeout)
            or min(self.deadline_seconds, self.call_timeout) <= 0
        ):
            raise InsightError("Grading time limits must be positive and finite")
        if self.roles.keys() != set(ROLES.values()) or any(
            not role.model or not role.candidates for role in self.roles.values()
        ):
            raise InsightError(
                "Kernel grading requires both model pins and worker-class lists"
            )


class GradeUnits:
    def __init__(self, config, run_dir, gdir, meter, max_calls, progress):
        self.config = config
        self.kernel = config.kernel
        self.progress = progress
        self.max_calls = max_calls
        self.calls = 0
        self.exhausted = False
        self.states = {}
        self.root = run_dir.resolve() / ".grade-units" / gdir.name
        (self.root.parent).mkdir(mode=0o700, exist_ok=True)
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.replay_dir = self.root / "replay"
        self.replay_index = self.root / "replay-units.json"
        self.replay_units = (
            read_json(self.replay_index) if self.replay_index.is_file() else {}
        )
        self.replay_lock = Lock()
        self.units_path = gdir / "units.json"
        self.receipts = read_json(self.units_path) if self.units_path.is_file() else {}
        self.states.update(
            {
                uid: {key: row[key] for key in ("status", "reason") if key in row}
                for uid, row in self.receipts.items()
            }
        )
        settings_path = self.root / "settings.json"
        settings = read_json(settings_path) if settings_path.is_file() else {}
        settings.setdefault("job", f"{run_dir.name}:{gdir.name}:{uuid4().hex}")
        settings.setdefault("base_meter", copy.deepcopy(meter))
        settings["base_meter"].pop("in_progress", None)
        settings["base_meter"].pop("interrupted", None)
        roles = {}
        for role, options in config.roles.items():
            previous = settings.get("roles", {}).get(role, {})
            if previous and options.model != previous["model"]:
                raise InsightError(
                    f"The {role} model pin differs from the saved worker-class run"
                )
            roles[role] = {
                "model": options.model,
                "worker_classes": list(options.candidates),
                "model_change_reason": options.model_change_reason,
            }
        settings.update(
            roles=roles, unit_size=config.unit_size, call_timeout=config.call_timeout
        )
        self.settings = settings
        self.ref = code_ref()
        if not self.ref:
            raise InsightError("Could not resolve this checkout's work-unit code ref")
        write_json(settings_path, settings, private=True, durable=True)

    def _save_checkpoint(self, item, result, call_digests=None):
        if not self.config.save_checkpoints:
            return
        validate("result", result)
        self.replay_dir.mkdir(mode=0o700, exist_ok=True)
        path = self.replay_dir / f"{item.unit['unit_id']}.json"
        if not path.is_file() or read_json(path)["attempt"] <= result["attempt"]:
            write_json(
                path,
                {
                    **{
                        key: result[key]
                        for key in ("attempt", "status", "checkpoint", "usage")
                    },
                    **(
                        {"call_digests": call_digests}
                        if call_digests is not None else {}
                    ),
                },
                private=True,
                durable=True,
            )

    def _save_receipt(self, unit, result):
        uid = unit["unit_id"]
        seed = self.root / "seeds" / f"{uid}.json"
        self.receipts[uid] = {
            **(
                {"carried_calls": len(read_json(seed)["usage"])}
                if seed.is_file()
                else {}
            ),
            "stage": unit["stage"],
            "role": unit["role"],
            "worker_classes": unit["worker_classes"],
            "worker_class": None
            if result["kernel"]["name"] == "Local"
            else result.get("worker_class"),
            **{
                key: result[key]
                for key in ("status", "attempt", "kernel", "usage", "cost", "reason")
                if key in result
            },
        }
        write_json(self.units_path, self.receipts, private=True, durable=True)

    def _save_hold(self, item, result):
        self._save_checkpoint(item, result)
        self._save_receipt(item.unit, result)

    def _state(self, item, state):
        self.states[item.unit["unit_id"]] = state
        self._show()

    def _show(self):
        if self.progress is None:
            return
        counts = Counter(state["status"] for state in self.states.values())
        held = sorted(
            {
                s["reason"]
                for s in self.states.values()
                if s["status"] == "held" and s.get("reason")
            }
        )
        reasons = f" ({', '.join(held)})" if held else ""
        self.progress(
            f"units: queued {counts['queued']}  held {counts['held']}{reasons}  "
            f"running {counts['running']}  done {counts['succeeded']}  "
            f"failed {counts['failed'] + counts['cancelled']}  planned {counts['planned']}"
        )

    def _unit(self, stage, tasks, generation):
        role = ROLES[stage]
        options = self.settings["roles"][role]
        reason = options["model_change_reason"]
        inputs = {"call_timeout": self.config.call_timeout, "tasks": tasks}
        if generation:
            inputs["retry_generation"] = generation
        unit = {
            "contract": CONTRACT,
            "app": APP,
            "job": self.settings["job"],
            "role": role,
            "stage": stage,
            "code_ref": self.ref,
            "command": "insight-unit",
            "model": options["model"],
            "allow_model_change": reason is not None,
            "model_change_reason": reason,
            "worker_classes": options["worker_classes"],
            "bundle": {
                "files": [{"path": "grade.json", "sha256": _task_digest(inputs)}]
            },
            "budget": {
                "max_calls": 100_000,
                "max_tokens": 100_000_000,
                "deadline_seconds": self.config.deadline_seconds,
            },
        }
        return {"unit": {**unit, "unit_id": unit_id(unit)}, **inputs}

    def _observe(self, uid):
        try:
            return retry_internal_error(self.kernel.observe, APP, uid)
        except KernelError as exc:
            if exc.code != "unknown_unit":
                raise
            return None

    def _plans(self, stage, tasks):
        # Keep previously submitted batch boundaries, even if a process died
        # after merging only part of a successful unit's output.
        pending = {key: task.inputs for key, task in tasks.items()}
        generations = Counter()
        plans = []
        saved_plans = map(
            read_json, sorted((self.root / "plans" / stage).glob("*.json"))
        )
        for saved in sorted(
            saved_plans,
            key=lambda plan: (
                plan["call_timeout"] == self.config.call_timeout,
                plan.get("retry_generation", 0),
            ),
            reverse=True,
        ):
            if not pending:
                break
            keys = saved["tasks"].keys() & pending.keys()
            if not keys or any(saved["tasks"][key] != pending[key] for key in keys):
                continue
            generation = saved.get("retry_generation", 0)
            if any(generations[key] > generation for key in keys):
                continue
            unit = saved["unit"]
            options = self.settings["roles"][unit["role"]]
            if unit["model_change_reason"] != options["model_change_reason"]:
                continue
            uid = unit["unit_id"]
            receipt = self.receipts.get(uid)
            if unit["code_ref"] == self.ref and (
                receipt and receipt.get("reason") == "grading_blinding_error"
            ):
                plans.append(
                    (saved, {"status": "failed", "reason": receipt["reason"]}, keys)
                )
                for key in keys:
                    del pending[key]
                continue
            state = self._observe(uid)
            if state is None and receipt:
                for key in keys:
                    generations[key] = generation + 1
                continue
            if unit["code_ref"] != self.ref:
                if state is None:
                    continue
                if state["status"] in {"failed", "cancelled"}:
                    self._record_retired(saved, state)
                    continue
            if state and state["status"] == "failed":
                if state["reason"] == "grading_reply_unusable":
                    # Keep billed usage in the old receipt. A new bundle
                    # identity starts with an empty checkpoint.
                    self._record_retired(saved, state)
                    for key in keys:
                        generations[key] = generation + 1
                    continue
                timeout_changed = saved["call_timeout"] != self.config.call_timeout
                if state["reason"] == "deadline_exceeded" and (
                    stage == "extract" or timeout_changed
                ):
                    root = self.root / "work" / uid
                    root.mkdir(mode=0o700, parents=True, exist_ok=True)
                    previous = self._collect_terminal(unit, state, root)
                    rmtree(root)
                    # Every checkpoint reply has a matching usage row. Keep
                    # the billed timeout in its receipt and retry in a new unit.
                    if stage == "extract" and any(
                        reply.get("error") == "timed_out"
                        for reply in previous["checkpoint"].values()
                    ):
                        for key in keys:
                            generations[key] = generation + 1
                        continue
                    if timeout_changed:
                        saved = self._unit(stage, saved["tasks"], generation)
                        new_id = saved["unit"]["unit_id"]
                        seed = self.root / "seeds" / f"{new_id}.json"
                        seed.parent.mkdir(mode=0o700, exist_ok=True)
                        write_json(
                            seed,
                            {key: previous[key] for key in ("checkpoint", "usage")},
                            private=True,
                            durable=True,
                        )
                        state = None
                elif state["reason"] != "grading_blinding_error" and timeout_changed:
                    self._record_retired(saved, state)
                    continue
            plans.append((saved, state, keys))
            for key in keys:
                del pending[key]
        size = self.config.unit_size if stage in {"extract", "verify"} else 1
        batch = {}

        def new_plan(batch):
            generation = max(generations[key] for key in batch)
            return self._unit(stage, batch, generation), None, batch.keys()

        overhead = len(
            _encoded({
                "call_timeout": self.config.call_timeout,
                "tasks": {},
                **({"retry_generation": max(generations.values())} if generations else {}),
            })
        )
        bytes_in_batch = overhead
        for key, inputs in pending.items():
            entry_bytes = len(_encoded({key: inputs})) - 2
            if overhead + entry_bytes > MAX_BUNDLE_BYTES:
                raise InsightError(
                    f"Grading input for {key} exceeds the work-unit bundle limit"
                )
            if batch and (
                len(batch) == size
                or bytes_in_batch + 2 + entry_bytes > MAX_BUNDLE_BYTES
            ):
                plans.append(new_plan(batch))
                batch = {}
                bytes_in_batch = overhead
            bytes_in_batch += entry_bytes + (2 if batch else 0)
            batch[key] = inputs
        if batch:
            plans.append(new_plan(batch))
        return sorted(
            plans, key=lambda plan: not (plan[1] and plan[1]["status"] not in TERMINAL)
        )

    def _collect_terminal(self, unit, state, root):
        uid = unit["unit_id"]
        previous = retry_internal_error(self.kernel.collect, APP, uid, root / "out")
        if (
            previous["attempt"] != state["attempt"]
            or previous["status"] != state["status"]
        ):
            raise InsightError(
                "Grading unit changed during resume. Rerun grading to collect its latest attempt."
            )
        validate("result", previous)
        self._save_checkpoint(PlannedUnit(unit, root, root), previous)
        if self.receipts.get(uid, {}).get("attempt", 0) < state["attempt"]:
            self._save_receipt(unit, previous)
        return previous

    def _record_retired(self, plan, state):
        unit = plan["unit"]
        uid = unit["unit_id"]
        if self.receipts.get(uid, {}).get("attempt", 0) < state["attempt"]:
            root = self.root / "work" / uid
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._collect_terminal(unit, state, root)
            rmtree(root)

    def _set_replay_unit(self, stage, key, uid):
        if self.config.save_checkpoints:
            with self.replay_lock:
                active = self.replay_units.setdefault(stage, {})
                if uid is None:
                    if key not in active:
                        return
                    del active[key]
                else:
                    active[key] = uid
                write_json(
                    self.replay_index, self.replay_units, private=True, durable=True
                )

    def forget_replay_task(self, stage, key):
        self._set_replay_unit(stage, key, None)

    def _prepare(self, plan, state):
        unit = plan["unit"]
        uid = unit["unit_id"]
        root = self.root / "work" / uid
        root.parent.mkdir(mode=0o700, exist_ok=True)
        root.mkdir(mode=0o700, exist_ok=True)
        attempt = None
        seed_path = self.root / "seeds" / f"{uid}.json"
        seed = read_json(seed_path) if seed_path.is_file() else None
        baseline = (
            (len(seed["usage"]) if seed else 0)
            if state is None
            else plan.get("baseline", 0)
        )
        remaining = (
            None
            if self.max_calls is None
            else (0 if self.exhausted else self.max_calls - self.calls)
        )
        if state is not None and (
            state["status"] == "cancelled"
            or (
                state["status"] == "failed"
                and state["reason"] != "grading_blinding_error"
            )
        ):
            previous = self._collect_terminal(unit, state, root)
            baseline = len(previous["usage"])
            attempt = state["attempt"]
            state = None
        elif state is not None and state["status"] in TERMINAL:
            baseline = (
                None  # Recollect an already completed unit without charging it again.
            )
        if (state is None and remaining is not None and remaining <= 0) or (
            state is not None
            and state["status"] not in TERMINAL
            and remaining is not None
            and unit["budget"]["max_calls"] - baseline > remaining
        ):
            return None, baseline
        bundle = root / "bundle"
        if state is None:
            unit = {
                **unit,
                "worker_classes": self.settings["roles"][unit["role"]][
                    "worker_classes"
                ],
                "budget": {
                    **unit["budget"],
                    "max_calls": baseline
                    + (100_000 if remaining is None else remaining),
                },
            }
            plans = self.root / "plans"
            plans.mkdir(mode=0o700, exist_ok=True)
            (plans / unit["stage"]).mkdir(mode=0o700, exist_ok=True)
            write_json(
                plans / unit["stage"] / f"{uid}.json",
                {**plan, "unit": unit, "baseline": baseline},
                private=True,
                durable=True,
            )
            write_bundle(
                bundle,
                unit,
                {
                    "grade.json": _encoded(
                        {
                            key: plan[key]
                            for key in ("call_timeout", "tasks", "retry_generation")
                            if key in plan
                        }
                    )
                },
                **(seed or {}),
            )
        return PlannedUnit(unit, bundle, root / "out", attempt, state), baseline

    def run(self, stage, tasks):
        """Yield (task key, error) for tasks whose unit cannot produce verdicts."""
        if not tasks:
            return
        plans = self._plans(stage, tasks)
        if self.progress:
            description = retry_internal_error(self.kernel.describe, APP)
            kernel = description["kernel"]
            self.progress(
                f"kernel {kernel['name']} {kernel['version']} ({CONTRACT}): {len(plans)} {stage} units planned"
            )
        for plan, _, _ in plans:
            self.states[plan["unit"]["unit_id"]] = {"status": "planned"}
        self._show()

        def collect(group):
            by_id = {}
            for plan, state, keys in group:
                uid = plan["unit"]["unit_id"]
                if (
                    state
                    and state.get("reason") == "grading_blinding_error"
                    and (
                        self.receipts.get(uid, {}).get("reason")
                        == "grading_blinding_error"
                    )
                ):
                    yield from (
                        (key, f"{stage} unit {uid}: grading_blinding_error")
                        for key in keys
                    )
                    continue
                item, baseline = self._prepare(plan, state)
                if item is None:
                    yield from (
                        (key, f"grading reached --max-model-calls ({self.max_calls})")
                        for key in keys
                    )
                else:
                    by_id[item.unit["unit_id"]] = (item, baseline, keys, plan["tasks"])
            if not by_id:
                return
            for item, result in run_units(
                self.kernel,
                APP,
                (row[0] for row in by_id.values()),
                on_state=self._state,
                on_checkpoint=self._save_hold if self.config.save_checkpoints else None,
            ):
                uid = item.unit["unit_id"]
                _, baseline, keys, original = by_id[uid]
                validate("result", result)
                spent = 0 if baseline is None else len(result["usage"]) - baseline
                if spent < 0 or (
                    self.max_calls is not None and spent > self.max_calls - self.calls
                ):
                    raise InsightError(
                        "Kernel returned usage outside the grading call budget"
                    )
                self.calls += spent
                self._save_receipt(item.unit, result)
                if result["status"] != "succeeded":
                    self._save_checkpoint(item, result)
                    # An uncommitted provider call is not in the usage rows.
                    # Leave the rest of a finite allowance unspent in this invocation.
                    reason = result.get("reason", result["status"])
                    if (
                        self.max_calls is not None
                        and baseline is not None
                        and reason != "grading_blinding_error"
                    ):
                        self.exhausted = True
                    rmtree(item.out_dir.parent)
                    yield from ((key, f"{stage} unit {uid}: {reason}") for key in keys)
                    continue
                if result["outputs"] != [OUTPUT]:
                    raise InsightError("Grading unit did not return its verdict output")
                values = decode_json(read_file(item.out_dir, OUTPUT))
                call_digests = None
                if isinstance(values, dict) and values.keys() == {"values", "call_digests"}:
                    call_digests = values["call_digests"]
                    values = values["values"]
                if not isinstance(values, dict) or values.keys() != original.keys():
                    raise InsightError(
                        "Grading unit returned verdicts for different inputs"
                    )
                self._save_checkpoint(item, result, call_digests)
                for key in sorted(keys):
                    self._set_replay_unit(stage, key, uid)
                    tasks[key].merge(values[key])
                rmtree(item.out_dir.parent)

        if self.max_calls is None:
            yield from collect(plans)
        else:
            # Reserve the remaining job allowance for one unit at a time, so
            # two runners can never spend the same call slot.
            for plan in plans:
                yield from collect([plan])

    def meter(self, prices):
        from .grade import _meter_call

        meter = copy.deepcopy(self.settings["base_meter"])
        for unit in self.receipts.values():
            for row in unit["usage"][unit.get("carried_calls", 0) :]:
                usage = {
                    "input": row["tokens_in"] - row["tokens_cached"],
                    "cached_input": row["tokens_cached"],
                    "output": row["tokens_out"],
                    "reasoning": 0,
                }
                if row["tokens_cache_write"] is not None:
                    usage["cache_write"] = row["tokens_cache_write"]
                _meter_call(
                    meter["by_role"][unit["role"]],
                    SimpleNamespace(usage=usage, model_id=row["model"]),
                    prices,
                )
        return meter
