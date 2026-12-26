"""Run a pinned batch of tool-free JSON calls and commit completed replies."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Event

from ..catalog import module_root
from ..insight.run import write_json
from ..judge_transport import (
    APPROVAL_REQUESTED,
    JudgeTransportError,
    normalize_diagnostic_detail,
)
from .contract import (
    EXIT_CODES,
    bundle_snapshot,
    decode_json,
    output_path,
    read_file,
    validate_checkpoint,
)

PROGRESS = ".progress.json"


@dataclass(frozen=True)
class Reply:
    value: object
    tokens_in: int
    tokens_out: int
    tokens_cached: int = 0
    tokens_cache_write: int | None = None
    billing_basis: str | None = None
    model: str | None = None
    raw: tuple[str, ...] = ()
    error: str | None = None
    reported_models: tuple[str, ...] = ()


def model_matches_pin(pin: str, served: str) -> bool:
    if served == pin:
        return True
    # An undated provider ID can report a dated snapshot of the same model.
    # An explicitly dated pin must match exactly.
    if pin.startswith("claude-"):
        suffix = r"-[0-9]{8}"
    elif re.match(r"(?:gpt-|o[0-9](?:-|$))", pin):
        suffix = r"-[0-9]{4}-[0-9]{2}-[0-9]{2}"
    else:
        return False
    return not re.search(suffix + "$", pin) and bool(
        re.fullmatch(re.escape(pin) + suffix, served)
    )


class RunnerStop(Exception):
    def __init__(
        self, status: str, reason: str | None = None, retry_at: str | None = None
    ):
        self.status = status
        self.reason = reason
        self.retry_at = retry_at
        super().__init__(reason or status)


def _report_adapter_error(exc: Exception) -> None:
    # Use the innermost Searchlight frame's code metadata. Exception messages,
    # source lines and frame locals can include payloads or credentials.
    location = "runner:call"
    trace = exc.__traceback__
    while trace is not None:
        frame = trace.tb_frame
        module = frame.f_globals.get("__name__", "")
        if module.startswith("sew."):
            location = f"{module.rsplit('.', 1)[-1]}:{frame.f_code.co_name}"
        trace = trace.tb_next
    diagnostic = f"sew-unit: adapter error {type(exc).__name__} at {location}"
    if isinstance(exc, JudgeTransportError):
        reason = str(exc)
        code = reason.partition(":")[0]
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
            code = "unrecognised"
        diagnostic += f" reason={code}"
        if (
            code in {"process_failed", APPROVAL_REQUESTED}
            and type(exc.exit_code) is int
        ):
            diagnostic += f" exit={exc.exit_code}"
        if reason in {"process_failed", APPROVAL_REQUESTED}:
            detail = normalize_diagnostic_detail(exc.detail)
            if detail:
                diagnostic += f" detail={detail}"
    print(diagnostic, file=sys.stderr)


def code_ref() -> str | None:
    root = module_root()
    if not (root / ".git").exists():
        # A deployed wheel can be bound to its own build ref by the launcher.
        return os.environ.get("WORK_UNIT_RUNNER_CODE_REF") or None
    for delay in (0.1, 0.2, None):
        try:
            return (
                subprocess.check_output(
                    ["git", "rev-parse", "HEAD"],
                    cwd=root,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=5,
                ).strip()
                or None
            )
        except subprocess.TimeoutExpired:
            pass
        except OSError as exc:
            if exc.errno not in {errno.EAGAIN, errno.ENOMEM}:
                return None
        except subprocess.SubprocessError:
            return None
        if delay is not None:
            time.sleep(delay)
    return None


def call_digest(index: int, payload: dict) -> str:
    data = json.dumps(
        [index, payload],
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def result_for(
    attempt, checkpoint, usage, *, status, outputs=(), reason=None, retry_at=None
):
    result = {
        "status": status,
        "attempt": attempt,
        "outputs": list(outputs),
        "checkpoint": checkpoint,
        "usage": usage,
    }
    if status in {"held", "failed"}:
        result["reason"] = reason
    if status == "held":
        result["retry_at"] = retry_at
    return result


def write_result(out: Path, result: dict) -> int:
    for name in ("checkpoint", "usage"):
        write_json(
            output_path(out, f"{name}.json"), result[name], private=True, durable=True
        )
    write_json(output_path(out, "result.json"), result, private=True, durable=True)
    return EXIT_CODES[result["status"]]


# A model gets the remaining limits for this execution, even on a resumed unit.
Model = Callable[[dict, int, float], Reply]


def execute_calls(
    unit: dict,
    attempt: int,
    calls: list[dict],
    out: Path,
    checkpoint: dict,
    usage: list,
    model: Model,
    *,
    started: float,
    clock: Callable[[], float] = time.monotonic,
    cancelled: Event | None = None,
) -> int:
    digests = [call_digest(index, payload) for index, payload in enumerate(calls)]

    def program(call):
        if checkpoint.keys() - set(digests):
            raise RunnerStop("failed", "runner_failure")
        return [
            call(digest, payload)
            for digest, payload in zip(digests, calls, strict=True)
        ]

    return execute_program(
        unit,
        attempt,
        out,
        checkpoint,
        usage,
        model,
        program,
        "replies.json",
        started=started,
        clock=clock,
        cancelled=cancelled,
    )


def execute_program(
    unit,
    attempt,
    out,
    checkpoint,
    usage,
    model,
    program,
    output,
    *,
    started,
    clock=time.monotonic,
    cancelled=None,
    cumulative_calls=False,
    reply_by_digest=None,
    reply_envelope=False,
):
    """Execute a deterministic program whose next call may depend on a reply."""
    budget = unit["budget"]
    outputs = []
    status, reason, retry_at = "succeeded", None, None
    paid_calls = len(checkpoint) if cumulative_calls else 0
    tokens = 0
    used = set()

    def check_cancelled():
        if cancelled is not None and cancelled.is_set():
            raise RunnerStop("cancelled")

    def call(digest, payload):
        nonlocal checkpoint, usage, paid_calls, tokens
        check_cancelled()
        if digest in used:
            raise RunnerStop("failed", "runner_failure")
        used.add(digest)
        if digest in checkpoint:
            return checkpoint[digest]
        remaining_seconds = budget["deadline_seconds"] - (clock() - started)
        remaining_tokens = budget["max_tokens"] - tokens
        if remaining_seconds <= 0:
            raise RunnerStop("failed", "deadline_exceeded")
        if paid_calls >= budget["max_calls"]:
            raise RunnerStop("failed", "max_calls_exhausted")
        if remaining_tokens <= 0:
            raise RunnerStop("failed", "max_tokens_exhausted")
        try:
            reply = (
                reply_by_digest(digest)
                if reply_by_digest is not None
                else model(payload, remaining_tokens, remaining_seconds)
            )
        except RunnerStop as stop:
            if stop.reason in {"runner_failure", APPROVAL_REQUESTED}:
                _report_adapter_error(stop.__cause__ or stop)
            stop.__cause__ = stop.__context__ = None
            stop.__suppress_context__ = True
            raise
        except Exception as exc:
            _report_adapter_error(exc)
            raise RunnerStop("failed", "runner_failure") from None
        if (
            not unit["allow_model_change"]
            and reply.model is not None
            and not model_matches_pin(unit["model"], reply.model)
        ):
            raise RunnerStop("failed", "model_pin_mismatch")
        row = {
            "call_digest": digest,
            "model": reply.model or unit["model"],
            "tokens_in": reply.tokens_in,
            "tokens_out": reply.tokens_out,
            "tokens_cached": reply.tokens_cached,
            "tokens_cache_write": reply.tokens_cache_write,
            "billing_basis": reply.billing_basis,
        }
        value = (
            {"value": reply.value, "raw": list(reply.raw), "error": reply.error}
            if reply_envelope
            else reply.value
        )
        if reply_envelope and unit["stage"] == "query-writer":
            value["reported_models"] = list(reply.reported_models)
        validate_checkpoint({digest: value}, [row])
        json.dumps(value, allow_nan=False, ensure_ascii=False).encode("utf-8")
        committed = {**checkpoint, digest: value}
        cumulative = [*usage, row]
        # Persist reply and metering in one atomic replacement.
        write_json(
            output_path(out, PROGRESS),
            {"checkpoint": committed, "usage": cumulative},
            private=True,
            durable=True,
        )
        checkpoint, usage = committed, cumulative
        paid_calls += 1
        tokens += reply.tokens_in + reply.tokens_out
        if reply.error == "max_output_tokens_exhausted":
            raise RunnerStop("failed", reply.error)
        if clock() - started > budget["deadline_seconds"]:
            raise RunnerStop("failed", "deadline_exceeded")
        if tokens > budget["max_tokens"]:
            raise RunnerStop("failed", "max_tokens_exhausted")
        return value

    try:
        value = program(call)
        check_cancelled()
        if checkpoint.keys() != used:
            raise RunnerStop("failed", "runner_failure")
        write_json(output_path(out, output), value, private=True, durable=True)
        outputs.append(output)
    except RunnerStop as stop:
        status, reason, retry_at = stop.status, stop.reason, stop.retry_at
    except (OSError, TypeError, ValueError):
        status, reason = "failed", "runner_failure"
    return write_result(
        out,
        result_for(
            attempt,
            checkpoint,
            usage,
            status=status,
            outputs=outputs,
            reason=reason,
            retry_at=retry_at,
        ),
    )


def run_bundle(
    bundle: Path,
    out: Path,
    attempt: int,
    *,
    factory,
    cancelled=None,
    reply_by_digest=None,
) -> int:
    started = time.monotonic()
    checkpoint, usage = {}, []
    try:
        unit = decode_json(read_file(bundle, "unit.json"))
        checkpoint, usage, files = bundle_snapshot(unit, bundle)
        ref = code_ref()
        if ref is None:
            raise RunnerStop("failed", "code_ref_unavailable")
        if unit["code_ref"] != ref:
            raise RunnerStop("failed", "code_ref_mismatch")
        if unit["app"] != "searchlight" or unit["command"] != "insight-unit":
            raise RunnerStop("failed", "runner_failure")
        model = None
        model_unit = unit

        def call(payload, tokens, seconds):
            nonlocal model
            if model is None:
                model = factory(model_unit)
            return model(payload, tokens, seconds)

        if "grade.json" in files:
            from ..insight.grade_units import run_grading_tasks

            return run_grading_tasks(
                unit,
                attempt,
                decode_json(files["grade.json"]),
                out,
                checkpoint,
                usage,
                call,
                started=started,
                cancelled=cancelled,
                reply_by_digest=reply_by_digest,
            )
        if reply_by_digest is not None:
            raise ValueError("digest replay requires a grading bundle")
        if "collection.json" in files:
            from ..insight.collection_units import run_collection_task

            return run_collection_task(
                unit,
                attempt,
                decode_json(files["collection.json"]),
                out,
                checkpoint,
                usage,
                call,
                started=started,
                cancelled=cancelled,
            )
        if "rubric.json" in files:
            from ..insight.rubric_units import run_rubric_tasks

            inputs = decode_json(files["rubric.json"])
            model_unit = {**unit, "rubric_harness": inputs["harness"]}
            return run_rubric_tasks(
                unit,
                attempt,
                inputs,
                out,
                checkpoint,
                usage,
                call,
                started=started,
                cancelled=cancelled,
            )
        calls = decode_json(files["calls.json"])
        if not isinstance(calls, list) or any(
            not isinstance(payload, dict) for payload in calls
        ):
            raise ValueError("calls.json must contain a list of payload objects")
        return execute_calls(
            unit,
            attempt,
            calls,
            out,
            checkpoint,
            usage,
            call,
            started=started,
            cancelled=cancelled,
        )
    except RunnerStop as stop:
        result = result_for(
            attempt,
            checkpoint,
            usage,
            status=stop.status,
            reason=stop.reason,
            retry_at=stop.retry_at,
        )
    except (OSError, KeyError, TypeError, ValueError):
        result = result_for(
            attempt, checkpoint, usage, status="failed", reason="runner_failure"
        )
    return write_result(out, result)
