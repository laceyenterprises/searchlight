"""Run a pinned batch of tool-free JSON calls and commit completed replies."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Event

from ..catalog import module_root
from ..insight.run import write_json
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
    budget = unit["budget"]
    digests = [call_digest(index, payload) for index, payload in enumerate(calls)]
    outputs = []
    status, reason, retry_at = "succeeded", None, None
    paid_calls = tokens = 0
    usage_by_digest = {row["call_digest"]: row for row in usage}
    try:
        if checkpoint.keys() - set(digests):
            raise RunnerStop("failed", "runner_failure")
        for digest, payload in zip(digests, calls, strict=True):
            if cancelled is not None and cancelled.is_set():
                raise RunnerStop("cancelled")
            if digest in checkpoint:
                continue
            remaining_seconds = budget["deadline_seconds"] - (clock() - started)
            remaining_tokens = budget["max_tokens"] - tokens
            if remaining_seconds <= 0:
                raise RunnerStop("failed", "deadline_exceeded")
            if paid_calls >= budget["max_calls"]:
                raise RunnerStop("failed", "max_calls_exhausted")
            if remaining_tokens <= 0:
                raise RunnerStop("failed", "max_tokens_exhausted")
            try:
                reply = model(payload, remaining_tokens, remaining_seconds)
            except RunnerStop:
                raise
            except Exception:
                # Adapter errors may contain private diagnostics.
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
            # Validate before committing. Persist reply and metering in one
            # atomic replacement, then export the portable pair at publication.
            validate_checkpoint({digest: reply.value}, [row])
            json.dumps(reply.value, allow_nan=False, ensure_ascii=False).encode("utf-8")
            committed = {**checkpoint, digest: reply.value}
            usage_by_digest[digest] = row
            cumulative = [usage_by_digest[key] for key in digests if key in committed]
            write_json(
                output_path(out, PROGRESS),
                {"checkpoint": committed, "usage": cumulative},
                private=True,
                durable=True,
            )
            checkpoint, usage = committed, cumulative
            paid_calls += 1
            tokens += reply.tokens_in + reply.tokens_out
            if clock() - started > budget["deadline_seconds"]:
                raise RunnerStop("failed", "deadline_exceeded")
            if tokens > budget["max_tokens"]:
                raise RunnerStop("failed", "max_tokens_exhausted")
        if cancelled is not None and cancelled.is_set():
            raise RunnerStop("cancelled")
        output = "replies.json"
        write_json(
            output_path(out, output),
            [checkpoint[digest] for digest in digests],
            private=True,
            durable=True,
        )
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
    bundle: Path, out: Path, attempt: int, *, factory, cancelled=None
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
        calls = decode_json(files["calls.json"])
        if not isinstance(calls, list) or any(
            not isinstance(payload, dict) for payload in calls
        ):
            raise ValueError("calls.json must contain a list of payload objects")
        model = None

        def call(payload, tokens, seconds):
            nonlocal model
            if model is None:
                model = factory(unit)
            return model(payload, tokens, seconds)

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
