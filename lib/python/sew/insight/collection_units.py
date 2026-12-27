"""Plan and run the model work of Insight collection."""

from __future__ import annotations

import hashlib
import math
import os
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from ..harnesses.grok import SPEC as GROK_SPEC
from ..judge_transport import (
    DEFAULT_JUDGE_MAX_TOTAL_TOKENS,
    DEFAULT_JUDGE_TIMEOUT_SECONDS,
    JudgeTransportError,
)
from ..kernel import Kernel, KernelError, PlannedUnit, run_units, unit_id
from ..kernel.contract import CONTRACT, TERMINAL, decode_json, read_file, write_bundle
from ..kernel.runner import Reply, RunnerStop, call_digest, code_ref, execute_program
from ..kernel.submission import retry_internal_error
from .catalog import InsightError, parse_profile, parse_shared, request_body
from .queries import WriterReplyError, write_queries
from .run import ModelCallLimit, execute_cell, json_text, read_json, write_json

NATIVE_HARNESSES = frozenset({"claude-code", "codex", GROK_SPEC.id})
APP = "searchlight"
INPUT = "collection.json"
OUTPUT = "collection-result.json"


def native_unit(profile, auth_mode):
    if profile.harness == GROK_SPEC.id:
        return auth_mode == "account"
    return profile.harness in NATIVE_HARNESSES and auth_mode in {"api-key", "broker"}


def run_collection_task(
    unit, attempt, inputs, out, checkpoint, usage, model, *, started, cancelled
):
    stage = unit["stage"]
    role = unit["role"]
    question = inputs["question"]
    if (stage, role) == ("query-writer", "extractor"):
        shared = parse_shared(inputs["shared"], INPUT)
        if (
            not os.environ.get("WORK_UNIT_MODEL_BASE_URL")
            and (harness := os.environ.get("WORK_UNIT_HARNESS"))
            and harness != inputs["harness"]
        ):
            raise RunnerStop("failed", "harness_mismatch")

        def program(call):
            index = 0
            reported = []

            def ask(payload):
                nonlocal index, reported
                digest = call_digest(index, payload)
                index += 1
                reply = call(digest, payload)
                reported = reply["reported_models"]
                if reply["error"]:
                    raise JudgeTransportError(reply["error"], retryable_reply=True)
                return reply["value"]

            try:
                written = write_queries(ask, shared, question)
            except WriterReplyError as exc:
                return {"writer_error": str(exc)}
            return {
                "written": written,
                "model": {
                    "harness": inputs["harness"],
                    "model": unit["model"],
                    "reported_models": reported,
                },
            }

        def invoke(payload, tokens, seconds):
            return model(payload, tokens, min(seconds, DEFAULT_JUDGE_TIMEOUT_SECONDS))

    elif stage == "native-cell" and role in NATIVE_HARNESSES:
        profile = parse_profile(inputs["profile"], INPUT)
        values, auth_mode = inputs["values"], inputs["auth_mode"]
        body = request_body(profile, question, values)
        if (
            not native_unit(profile, auth_mode)
            or not profile.runnable
            or profile.query_variant
            or profile.harness != role
            or body["model"] != unit["model"]
        ):
            raise ValueError("invalid native cell bundle")

        def program(call):
            return call(call_digest(0, inputs), inputs)

        def invoke(_payload, tokens, seconds):
            attempted = False

            def track_submission(value):
                nonlocal attempted
                attempted = value

            record = execute_cell(
                profile,
                question,
                values=values,
                transport=None,
                resolver=None,
                legacy_content=inputs["legacy_content"],
                harness_auth=auth_mode,
                on_submission=track_submission,
                unit_budget=(tokens, seconds),
                cancelled=cancelled,
            )
            metered = record.get("usage") or {}
            value = {"record": record, "attempted": attempted}
            if role == GROK_SPEC.id:
                # Messages usage reports uncached input and cache reads separately.
                cached = metered.get("cache_read_input_tokens", 0)
                return Reply(
                    value,
                    metered.get("input_tokens", 0) + cached,
                    metered.get("output_tokens", 0),
                    cached,
                    billing_basis="subscription",
                )
            cached = metered.get("cached_input", 0)
            return Reply(
                value,
                metered.get("input", 0) + cached,
                metered.get("output", 0) + metered.get("reasoning", 0),
                cached,
                metered.get("cache_write"),
                "subscription" if record["auth"] == "subscription" else "metered-api",
            )

    else:
        raise ValueError("invalid collection stage")

    return execute_program(
        unit,
        attempt,
        out,
        checkpoint,
        usage,
        invoke,
        program,
        OUTPUT,
        started=started,
        cancelled=cancelled,
        cumulative_calls=True,
        reply_envelope=stage == "query-writer",
    )


@dataclass(frozen=True)
class CollectionKernel:
    kernel: Kernel
    classes: dict
    writer_harness: str

    def require_class(self, role):
        if not self.classes.get(role):
            raise InsightError(f"Kernel collection requires --{role}-worker-class")


class CollectionUnits:
    """Reattach to an admitted unit before allocating another reservation."""

    def __init__(self, config, run_dir, progress):
        self.config = config
        self.kernel = config.kernel
        self.progress = progress
        self.root = run_dir.resolve() / ".collection-units"
        self.root.mkdir(mode=0o700, exist_ok=True)
        path = self.root / "job.json"
        if not path.is_file():
            write_json(
                path,
                f"{run_dir.name}:collection:{uuid4().hex}",
                private=True,
                durable=True,
            )
        self.job = read_json(path)

    def plan(
        self,
        stage,
        role,
        model,
        inputs,
        *,
        budget,
        pending_id=None,
        replace_stale=False,
    ):
        self.config.require_class(role)
        key = [stage, inputs["question"]["id"], inputs.get("profile", {})]
        path = self.root / f"{call_digest(0, key)}.json"
        payload = json_text(inputs).encode("utf-8")
        bundle = {
            "files": [{"path": INPUT, "sha256": hashlib.sha256(payload).hexdigest()}]
        }
        observed = None
        if (
            not replace_stale
            and path.is_file()
            and (stage != "native-cell" or pending_id is not None)
        ):
            saved = read_json(path)
            if saved["bundle"] == bundle and saved["model"] == model:
                try:
                    observed = retry_internal_error(
                        self.kernel.observe, APP, saved["unit_id"]
                    )
                except KernelError as exc:
                    if exc.code != "unknown_unit":
                        raise
                    if pending_id == saved["unit_id"]:
                        # The caller decides whether the missing unit can be
                        # submitted again using its durable admission marker.
                        return (
                            {
                                **saved,
                                "worker_classes": list(self.config.classes[role]),
                            },
                            payload,
                            None,
                        )
                if observed is not None:
                    if pending_id is not None and saved["unit_id"] != pending_id:
                        raise InsightError("The reserved cell's unit does not match")
                    # A completed writer with no active marker has already
                    # been handled. A missing receipt can mean invalid replies.
                    if pending_id is not None or observed["status"] != "succeeded":
                        return saved, payload, observed
        if pending_id is not None:
            raise InsightError(
                "Resume the reserved cell with its original collection inputs"
            )
        if budget["max_calls"] < 1:
            raise ModelCallLimit
        ref = code_ref()
        if ref is None:
            raise InsightError("Could not resolve this checkout's work-unit code ref")
        unit = {
            "contract": CONTRACT,
            "app": APP,
            # A new execution can have the same inputs as a settled one.
            "job": f"{self.job}:{uuid4().hex}",
            "role": role,
            "stage": stage,
            "worker_classes": list(self.config.classes[role]),
            "model": model,
            "allow_model_change": False,
            "model_change_reason": None,
            "code_ref": ref,
            "command": "insight-unit",
            "bundle": bundle,
            "budget": budget,
        }
        unit["unit_id"] = unit_id(unit)
        write_json(path, unit, private=True, durable=True)
        return unit, payload, None

    @staticmethod
    def needs_new_ref(plan):
        unit, _, state = plan
        if state is not None and state["status"] not in {"failed", "cancelled"}:
            return False
        ref = code_ref()
        if ref is None:
            raise InsightError("Could not resolve this checkout's work-unit code ref")
        return unit["code_ref"] != ref

    def _terminal_result(self, uid, observed, out):
        result = retry_internal_error(self.kernel.collect, APP, uid, out)
        if (result["attempt"], result["status"]) != (
            observed["attempt"],
            observed["status"],
        ):
            raise InsightError("The unit changed during collection")
        return result

    def record_retired_cell(self, plan):
        unit, _, observed = plan
        if observed is None:
            return
        uid = unit["unit_id"]
        with TemporaryDirectory(dir=self.root) as scratch:
            try:
                result = self._terminal_result(uid, observed, Path(scratch) / "out")
            except KernelError as exc:
                if exc.code != "result_unavailable":
                    raise
                result = {**observed, "usage": None}
        write_json(
            self.root / f"retired-{uid}.json",
            {key: result[key] for key in ("attempt", "status", "usage")},
            private=True,
            durable=True,
        )

    def collect(
        self,
        plan,
        *,
        account=None,
        question_id=None,
        retry_terminal=True,
        on_admitted=None,
    ):
        unit, payload, observed = plan
        uid = unit["unit_id"]

        def state_changed(_item, state):
            if on_admitted is not None:
                on_admitted()
            if self.progress is not None:
                reason = state.get("reason")
                description = (
                    f" ({reason})"
                    if reason
                    in {"provider_quota_exhausted", "sign_in_required", "window_pacing"}
                    else ""
                )
                self.progress(
                    f"unit {unit['stage']} {uid[:12]} {state['status']}{description}"
                )

        with TemporaryDirectory(dir=self.root) as scratch:
            bundle, out = Path(scratch) / "bundle", Path(scratch) / "out"
            retry_after = None
            if account is not None and observed and observed["status"] not in TERMINAL:
                known = account.unit_calls.get(uid, {}).get("completed", 0)
                allocation = (account.active_writer or {}).get(
                    "max_calls", unit["budget"]["max_calls"]
                )
                if account.limit - account.calls < allocation - known:
                    raise InsightError(
                        "The active query writer needs its original model-call allowance"
                    )
            if observed and observed["status"] in {"failed", "cancelled"}:
                if not retry_terminal and account is None:
                    try:
                        return self._terminal_result(uid, observed, out), None
                    except KernelError as exc:
                        if exc.code != "result_unavailable":
                            raise
                        return observed, None
                if account is not None:
                    try:
                        previous = self._terminal_result(uid, observed, out)
                    except KernelError as exc:
                        if retry_terminal or exc.code != "result_unavailable":
                            raise
                        # Preserve known calls and reserve an unconfirmed call
                        # for the retired attempt, even without its result.
                        previous = {**observed, "usage": []}
                    account.record_unit_calls(uid, previous)
                    if not retry_terminal:
                        return previous, None
                    completed = len(previous["usage"])
                    remaining = account.limit - account.calls
                    if completed < 2 and remaining <= 0:
                        raise ModelCallLimit
                    unit = {
                        **unit,
                        "budget": {
                            **unit["budget"],
                            "max_calls": min(2, completed + max(0, remaining)),
                        },
                    }
                unit = {
                    **unit,
                    "worker_classes": list(self.config.classes[unit["role"]]),
                }
                retry_after, observed = observed["attempt"], None
            if account is not None:
                if observed is None and retry_after is None:
                    allowed = min(
                        unit["budget"]["max_calls"], account.limit - account.calls
                    )
                    if allowed <= 0:
                        raise ModelCallLimit
                    unit = {**unit, "budget": {**unit["budget"], "max_calls": allowed}}
                if observed is None or account.active_writer is None:
                    account.set_active_writer(
                        {
                            "question_id": question_id,
                            "unit_id": uid,
                            "max_calls": unit["budget"]["max_calls"],
                        }
                    )
            write_bundle(bundle, unit, {INPUT: payload})
            item = PlannedUnit(unit, bundle, out, retry_after, observed)

            def count_checkpoint(_item, result):
                account.record_unit_calls(uid, result)

            ((_, result),) = run_units(
                self.kernel,
                APP,
                [item],
                on_state=state_changed,
                on_checkpoint=count_checkpoint if account is not None else None,
            )
            if account is not None:
                account.record_unit_calls(uid, result)
            if result["status"] != "succeeded":
                return result, None
            if result["outputs"] != [OUTPUT]:
                raise InsightError(
                    "Collection unit did not produce its expected output"
                )
            return result, decode_json(read_file(out, OUTPUT))

    def writer(self, shared, question, model, *, on_retired_usage, replace_stale=False):
        if not model.model_id:
            raise InsightError("Kernel collection requires --extractor-model")
        plan = self.plan(
            "query-writer",
            "extractor",
            model.model_id,
            {
                "shared": shared.raw,
                "question": question,
                "harness": self.config.writer_harness,
            },
            budget={
                "max_calls": min(2, model.limit - model.calls),
                "max_tokens": 2 * DEFAULT_JUDGE_MAX_TOTAL_TOKENS,
                "deadline_seconds": math.ceil(2 * DEFAULT_JUDGE_TIMEOUT_SECONDS + 10),
            },
            pending_id=model.active_writer["unit_id"] if model.active_writer else None,
            replace_stale=replace_stale,
        )
        if self.needs_new_ref(plan):
            if plan[2] is not None:
                result, _ = self.collect(plan, account=model, retry_terminal=False)
                if result["usage"] or plan[0]["unit_id"] in model.unit_calls:
                    on_retired_usage()
            model.set_active_writer(None)
            return self.writer(
                shared, question, model, on_retired_usage=on_retired_usage, replace_stale=True
            )
        return self.collect(plan, account=model, question_id=question["id"])

    def cell(self, profile, question, values, auth_mode, legacy_content, pending_id):
        model = request_body(profile, question, values).get("model")
        if not isinstance(model, str) or not model.strip():
            raise InsightError(
                f"{profile.arm_id} needs a model pin for kernel collection"
            )
        return self.plan(
            "native-cell",
            profile.harness,
            model,
            {
                "profile": profile.raw,
                "question": question,
                "values": values,
                "auth_mode": auth_mode,
                "legacy_content": legacy_content,
            },
            budget={
                "max_calls": 1,
                "max_tokens": 100_000_000,
                "deadline_seconds": math.ceil(profile.timeout_seconds + 30),
            },
            pending_id=pending_id,
        )
