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
BLINDING_ERROR = "grading_blinding_error"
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


def grading_unit(stage, job, ref, model, classes, reason, inputs, deadline_seconds):
    unit = {
        "contract": CONTRACT,
        "app": APP,
        "job": job,
        "role": ROLES[stage],
        "stage": stage,
        "code_ref": ref,
        "command": "insight-unit",
        "model": model,
        "allow_model_change": reason is not None,
        "model_change_reason": reason,
        "worker_classes": classes,
        "bundle": {"files": [{"path": "grade.json", "sha256": _task_digest(inputs)}]},
        "budget": {
            "max_calls": 100_000,
            "max_tokens": 100_000_000,
            "deadline_seconds": deadline_seconds,
        },
    }
    return {**unit, "unit_id": unit_id(unit)}


def extract_task_inputs(
    record, question, digest, rendered, extraction_version, extract_mode
):
    from .grade import EXTRACT_V2, _rendered

    # Pass only the material used by extract_cell to the runner.
    material = {key: record[key] for key in ("kind", "notices") if key in record}
    material["items"] = [
        {
            key: item[key]
            for key in ("url", "title", "published", "text", "page_text")
            if key in item
        }
        for item in record.get("items") or ()
    ]
    material["response"] = bool(record.get("response"))
    if (
        rendered is None
        and material["response"]
        and (
            not material["items"]
            or (extraction_version == EXTRACT_V2 and record.get("kind") == "answer")
        )
    ):
        rendered = _rendered(record)
    return {
        "input_digest": digest,
        "question": question,
        "record": material,
        "rendered": [rendered.answer_text, rendered.sources, rendered.render]
        if rendered
        else None,
        "extraction_version": extraction_version,
        "extract_mode": extract_mode,
    }


def _blinding_keys(reason, tasks):
    if reason == BLINDING_ERROR:
        # Older runners did not identify the task. Replan old multi-task batches.
        return set(tasks) if len(tasks) == 1 else set()
    return {key for key in tasks if reason == _blinding_reason(key, tasks)}


def _blinding_reason(key, tasks):
    return (
        BLINDING_ERROR if len(tasks) == 1 else f"{BLINDING_ERROR}:{_task_digest(key)}"
    )


def _execute_task(stage, key, original, call, calls):
    from . import answers, grade

    config = copy.deepcopy(original)
    config.pop("input_digest", None)
    scope = [stage, key, _task_digest(original)]
    index = 0
    raw = []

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
                    reply["raw"] or ([reply["value"]] if reply["error"] is None else [])
                )
            )
        return reply

    def model(payload):
        reply = invoke(payload)
        if (
            stage == "extract"
            and config.get("extraction_version", grade.EXTRACT_V2) == grade.EXTRACT_V2
            and reply["error"] == "response_not_json"
        ):
            reply = invoke(payload)
        if reply["error"] is not None:
            raise JudgeTransportError(reply["error"], retryable_reply=True)
        return reply["value"]

    if stage == "extract":
        rendered = config.pop("rendered")
        if rendered is not None:
            config["record"]["_rendered_answer"] = answers.RenderedAnswer(*rendered)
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


def _extraction_seed(tasks, checkpoint):
    # Reconstruct each task's call sequence up to the first missing reply or
    # timeout. Replacing that timeout can change all subsequent call digests.
    reusable = {}

    def lookup(digest, payload):
        reply = checkpoint.get(digest)
        if reply is None or reply.get("error") == "timed_out":
            raise RunnerStop("failed", "deadline_exceeded")
        reusable[digest] = reply
        return reply

    for key, task in tasks.items():
        try:
            _execute_task("extract", key, task, lookup, [])
        except (
            RunnerStop,
            JudgeTransportError,
            InsightError,
            KeyError,
            TypeError,
            ValueError,
        ):
            continue
    return reusable


def run_grading_tasks(
    unit, attempt, inputs, out, checkpoint, usage, model, **execution
):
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

        try:
            values = {}
            for key, task in tasks.items():
                try:
                    digests[key] = []
                    values[key] = _execute_task(stage, key, task, call, digests[key])
                except BlindingError:
                    raise RunnerStop("failed", _blinding_reason(key, tasks)) from None
            return {"values": values, "call_digests": digests}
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
                        if call_digests is not None
                        else {}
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
        unit = grading_unit(
            stage,
            self.settings["job"],
            self.ref,
            options["model"],
            options["worker_classes"],
            reason,
            inputs,
            self.config.deadline_seconds,
        )
        return {"unit": unit, **inputs}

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
        candidates = []
        deadlines = []
        deadline_generations = Counter()
        for path in sorted((self.root / "plans" / stage).glob("*.json")):
            saved = read_json(path)
            keys = saved["tasks"].keys() & pending.keys()
            if not keys or any(saved["tasks"][key] != pending[key] for key in keys):
                continue
            generation = saved.get("retry_generation", 0)
            unit = saved["unit"]
            options = self.settings["roles"][unit["role"]]
            if unit["model_change_reason"] != options["model_change_reason"]:
                continue
            uid = unit["unit_id"]
            receipt = self.receipts.get(uid, {})
            reason = receipt.get("reason", "")
            if unit["code_ref"] == self.ref and reason.startswith(BLINDING_ERROR):
                state = {"status": "failed", "reason": reason}
            else:
                state = self._observe(uid)
            timeout_matches = saved["call_timeout"] == self.config.call_timeout
            priority = 0
            if state and state["status"] in {"failed", "cancelled"}:
                reason = state.get("reason", "")
                if unit["code_ref"] != self.ref:
                    self._record_retired(saved, state)
                    continue
                if reason.startswith(BLINDING_ERROR):
                    if "attempt" in state:
                        self._record_retired(saved, state)
                    for key in keys:
                        generations[key] = max(generations[key], generation + 1)
                    keys &= _blinding_keys(reason, saved["tasks"])
                    priority = 2
                elif reason == "grading_reply_unusable":
                    self._record_retired(saved, state)
                    for key in keys:
                        generations[key] = max(generations[key], generation + 1)
                    continue
                elif reason == "deadline_exceeded":
                    deadlines.append((saved, state, keys, generation))
                    for key in saved["tasks"]:
                        deadline_generations[key] = max(
                            deadline_generations[key], generation + 1
                        )
                    continue
                elif not timeout_matches:
                    self._record_retired(saved, state)
                    continue
                else:
                    for key in keys:
                        generations[key] = max(generations[key], generation)
            elif state is not None:
                priority = 3
            elif receipt:
                for key in keys:
                    generations[key] = max(generations[key], generation + 1)
                continue
            elif unit["code_ref"] != self.ref or not timeout_matches:
                continue
            rank = (priority, timeout_matches, generation)
            candidates.append((rank, saved, state, keys))

        def assign(saved, state, keys):
            plans.append((saved, state, keys))
            for key in keys:
                del pending[key]

        def eligible(keys, generation):
            keys = keys & pending.keys()
            if any(generations[key] > generation for key in keys):
                return set()
            return keys

        ordered = sorted(candidates, key=lambda row: row[0], reverse=True)
        # Collect active or completed work before fetching any deadline results.
        for (priority, _, _), saved, state, keys in ordered:
            if priority and (keys := keys & pending.keys()):
                assign(saved, state, keys)

        seeds = []
        for saved, state, keys, generation in deadlines:
            if keys := eligible(keys, generation):
                seed, committed = self._deadline_seed(stage, saved, state)
                rank = (
                    committed,
                    saved["call_timeout"] == self.config.call_timeout,
                    generation,
                )
                seeds.append((rank, saved, state, keys, seed))
        for (_, _, generation), saved, state, keys, seed in sorted(
            seeds, key=lambda row: row[0], reverse=True
        ):
            if not (keys := eligible(keys, generation)):
                continue
            if seed is not None:
                replacement = max(
                    max(generations[key], deadline_generations[key])
                    for key in saved["tasks"]
                )
                saved = self._unit(stage, saved["tasks"], replacement)
                new_id = saved["unit"]["unit_id"]
                state = self._observe(new_id)
                if state is None:
                    path = self.root / "seeds" / f"{new_id}.json"
                    path.parent.mkdir(mode=0o700, exist_ok=True)
                    write_json(path, seed, private=True, durable=True)
                else:
                    path = self.root / "plans" / stage / f"{new_id}.json"
                    if not path.is_file():
                        raise InsightError(
                            "Missing plan for an existing grading replacement"
                        )
                    saved = read_json(path)
            assign(saved, state, keys)

        for (priority, _, generation), saved, state, keys in ordered:
            if not priority and (keys := eligible(keys, generation)):
                assign(saved, state, keys)
        size = self.config.unit_size if stage in {"extract", "verify"} else 1
        batch = {}

        def new_plan(batch):
            generation = max(generations[key] for key in batch)
            return self._unit(stage, batch, generation), None, batch.keys()

        overhead = len(
            _encoded(
                {
                    "call_timeout": self.config.call_timeout,
                    "tasks": {},
                    **(
                        {"retry_generation": max(generations.values())}
                        if generations
                        else {}
                    ),
                }
            )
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

    def _deadline_seed(self, stage, plan, state):
        unit = plan["unit"]
        root = self.root / "work" / unit["unit_id"]
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            previous = self._collect_terminal(unit, state, root)
        except KernelError as exc:
            if exc.code != "result_unavailable":
                raise
            return {"checkpoint": {}, "usage": []}, 0
        finally:
            rmtree(root)
        checkpoint = previous["checkpoint"]
        if stage == "extract" and any(
            reply.get("error") == "timed_out" for reply in checkpoint.values()
        ):
            checkpoint = _extraction_seed(plan["tasks"], checkpoint)
        if plan["call_timeout"] == self.config.call_timeout and len(checkpoint) == len(
            previous["checkpoint"]
        ):
            return None, len(checkpoint)
        return {
            "checkpoint": checkpoint,
            "usage": [
                row for row in previous["usage"] if row["call_digest"] in checkpoint
            ],
        }, len(checkpoint)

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
                and not state["reason"].startswith(BLINDING_ERROR)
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

        replan = {}

        def collect(group):
            by_id = {}
            for plan, state, keys in group:
                uid = plan["unit"]["unit_id"]
                if state and state.get("reason", "").startswith(BLINDING_ERROR):
                    yield from (
                        (key, f"{stage} unit {uid}: {BLINDING_ERROR}") for key in keys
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
                        and not reason.startswith(BLINDING_ERROR)
                    ):
                        self.exhausted = True
                    rmtree(item.out_dir.parent)
                    if reason.startswith(BLINDING_ERROR):
                        blocked = keys & _blinding_keys(reason, original)
                        replan.update(
                            (key, tasks[key]) for key in sorted(keys - blocked)
                        )
                        keys = blocked
                        reason = BLINDING_ERROR
                    yield from ((key, f"{stage} unit {uid}: {reason}") for key in keys)
                    continue
                if result["outputs"] != [OUTPUT]:
                    raise InsightError("Grading unit did not return its verdict output")
                values = decode_json(read_file(item.out_dir, OUTPUT))
                call_digests = None
                if isinstance(values, dict) and values.keys() == {
                    "values",
                    "call_digests",
                }:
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

        while plans:
            if self.max_calls is None:
                yield from collect(plans)
            else:
                # Reserve the remaining job allowance for one unit at a time.
                for plan in plans:
                    yield from collect([plan])
            plans = self._plans(stage, replan) if replan else []
            replan.clear()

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
