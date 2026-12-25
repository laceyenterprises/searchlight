"""Drive the portable fixture vectors through a kernel's public operations."""

from __future__ import annotations

import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from ..catalog import module_root
from ..host import HostUnavailable
from .contract import TERMINAL, KernelError, read_json, unit_id, validate, write_bundle
from .fixture import FIXTURES, control_path
from .protocol import CommandKernel, HostKernel, check_description


class VectorFailure(Exception):
    pass


_VECTOR_ERRORS = (
    VectorFailure, KernelError, HostUnavailable, OSError, TypeError, ValueError
)


def _matches(value, expected):
    return all(key in value and value[key] == item for key, item in expected.items())


@dataclass(frozen=True)
class _Wait:
    seconds: int
    observe_interval: float
    clock: Callable[[], float]
    sleep: Callable[[float], None]

    def until(self, read, matches, description, *, interval=0.02):
        deadline = self.clock() + self.seconds
        while True:
            value = read()
            if matches(value):
                return value
            remaining = deadline - self.clock()
            if remaining <= 0:
                break
            self.sleep(min(interval, remaining))
        raise VectorFailure(description)


@dataclass
class _Submitted:
    unit: dict
    attempts: set[int] = field(default_factory=set)
    held_attempt: int | None = None
    cancelled_hold: int | None = None
    ambiguous: bool = False

    def record_state(self, state):
        self.held_attempt = state["attempt"] if state["status"] == "held" else None


def _observe(kernel, app, uid):
    state = kernel.observe(app, uid)
    validate("state", state)
    if state["unit_id"] != uid:
        raise VectorFailure("wrong unit ID")
    return state


def _cancel(kernel, app, uid, entry):
    response = kernel.cancel(app, uid)
    if (
        entry is not None
        and entry.held_attempt is not None
        and isinstance(response, dict)
        and response.get("unit_id") == uid
        and response.get("attempt") == entry.held_attempt
        and response.get("status") == "cancelled"
    ):
        validate("state", response)
        entry.cancelled_hold = entry.held_attempt
    return response


def _settle(kernel, app, submitted, wait):
    if not submitted:
        return
    pending = submitted.copy()
    errors = []
    transient = {}

    def settled():
        for uid, entry in list(pending.items()):
            try:
                state = _observe(kernel, app, uid)
            except KernelError as exc:
                if exc.code == "internal_error":
                    transient[uid] = exc.code
                    continue
                if exc.code != "unknown_unit" or not entry.ambiguous:
                    errors.append(exc.code)
            except (HostUnavailable, OSError) as exc:
                transient[uid] = type(exc).__name__
                continue
            except (VectorFailure, TypeError, ValueError):
                errors.append("invalid state")
            else:
                transient.pop(uid, None)
                entry.ambiguous = False
                cancelled_hold = (
                    state["status"] == "held"
                    and state["attempt"] == entry.cancelled_hold
                )
                if state["status"] not in TERMINAL and not cancelled_hold:
                    continue
            transient.pop(uid, None)
            del pending[uid]
        return not pending

    try:
        wait.until(
            settled,
            bool,
            "timed out waiting for submitted units to settle",
            interval=wait.observe_interval,
        )
    except VectorFailure as exc:
        details = [*errors, *transient.values()]
        if details:
            raise VectorFailure(f"{exc} ({', '.join(details)})") from None
        raise
    if errors:
        raise VectorFailure(f"could not verify settlement ({', '.join(errors)})")


def _failure_reason(exc):
    return (
        str(exc)
        if isinstance(exc, VectorFailure)
        else "invalid response or fixture files"
    )


def _lifecycle(kernel, vector, root, controls, job, wait):
    app = vector["app"]
    units = {}
    for name, definition in vector["units"].items():
        unit = {**definition["unit"], "job": f"{job}:{definition['unit']['job']}"}
        unit["unit_id"] = unit_id(unit)
        files = {
            path: text.encode("utf-8") for path, text in definition["files"].items()
        }
        if padding := definition.get("padding_bytes"):
            files["padding.bin"] = b"x" * padding
        units[name] = unit, files
    submitted = {}
    try:
        _steps(kernel, vector, root, controls, units, submitted, wait)
    except Exception as exc:
        for uid, entry in submitted.items():
            with suppress(Exception):
                state = _observe(kernel, app, uid)
                entry.ambiguous = False
                entry.attempts.add(state["attempt"])
                entry.record_state(state)
            with suppress(Exception):
                _cancel(kernel, app, uid, entry)
            for attempt in entry.attempts:
                marker = control_path(controls, entry.unit, attempt, "finish")
                with suppress(OSError):
                    marker.parent.mkdir(parents=True, exist_ok=True)
                    marker.touch()
        try:
            _settle(kernel, app, submitted, wait)
        except VectorFailure as settlement:
            if isinstance(exc, _VECTOR_ERRORS):
                raise VectorFailure(f"{_failure_reason(exc)}. {settlement}") from exc
            exc.add_note(str(settlement))
        raise
    _settle(kernel, app, submitted, wait)


def _steps(kernel, vector, root, controls, units, submitted, wait):
    app = vector["app"]
    metadata = None
    for index, step in enumerate(vector["steps"]):
        op, expected = step["op"], step.get("expect", {})
        if op == "describe":
            response = kernel.describe(app)
            check_description(response)
            metadata = response["kernel"]
            if not _matches(response, expected):
                raise VectorFailure("unexpected kernel description")
            continue
        unit, files = units[step["unit"]]
        uid = unit["unit_id"]
        if op in {"signal", "wait_signal"}:
            marker = control_path(controls, unit, step["attempt"], step["signal"])
            if op == "signal":
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.touch()
            else:
                wait.until(
                    marker.exists, bool, f"timed out waiting for {step['signal']}"
                )
            continue
        try:
            if op == "submit":
                latest = {**unit, **step.get("revise", {})}
                bundle = root / f"bundle-{index}"
                write_bundle(bundle, latest, files)
                retry = (
                    {"retry_after_attempt": step["retry_after_attempt"]}
                    if "retry_after_attempt" in step
                    else {}
                )
                try:
                    response = kernel.submit(latest, bundle, **retry)
                except (KernelError, HostUnavailable, OSError) as exc:
                    if not isinstance(exc, KernelError) or exc.code == "internal_error":
                        entry = submitted.setdefault(uid, _Submitted(unit))
                        entry.ambiguous = True
                        entry.attempts.add(retry.get("retry_after_attempt", 0) + 1)
                    raise
                entry = submitted.setdefault(uid, _Submitted(unit))
                entry.ambiguous = False
                attempt = response.get("attempt")
                if type(attempt) is int and attempt >= 1:
                    entry.attempts.add(attempt)
            elif op == "observe":

                def observe():
                    state = _observe(kernel, app, uid)
                    if uid in submitted:
                        submitted[uid].record_state(state)
                    return state

                response = (
                    wait.until(
                        observe,
                        lambda state: _matches(state, expected),
                        f"timed out waiting for {expected}",
                        interval=wait.observe_interval,
                    )
                    if step.get("wait")
                    else observe()
                )
            elif op == "cancel":
                response = _cancel(kernel, app, uid, submitted.get(uid))
            elif op == "collect":
                response = kernel.collect(app, uid, root / f"out-{index}")
                validate("result", response)
                if metadata is not None and response["kernel"] != metadata:
                    raise VectorFailure(
                        "published Result has different kernel metadata"
                    )
                for path, contents in step.get("files", {}).items():
                    if read_json(root / f"out-{index}" / path) != contents:
                        raise VectorFailure("incorrect output file")
            else:
                raise VectorFailure("unknown vector operation")
        except KernelError as exc:
            if exc.code == step.get("error"):
                continue
            raise VectorFailure(f"step {index + 1} {op} returned {exc.code}") from None
        if "error" in step:
            raise VectorFailure(
                f"step {index + 1} {op} accepted a request expecting {step['error']}"
            )
        if op in {"submit", "observe", "cancel"}:
            validate("state", response)
            expected = {**expected, "unit_id": uid}
            if op != "observe" and uid in submitted and response["unit_id"] == uid:
                submitted[uid].record_state(response)
        if not _matches(response, expected):
            raise VectorFailure(
                f"step {index + 1} {op} returned unexpected state or Result fields"
            )


def conformance(
    kernel,
    controls: Path,
    *,
    wait_seconds=None,
    stream=None,
    clock=time.monotonic,
    sleep=time.sleep,
) -> int:
    stream = sys.stdout if stream is None else stream
    remote = isinstance(kernel, (HostKernel, CommandKernel))
    if wait_seconds is None:
        wait_seconds = 180 if remote else 20
    wait = _Wait(wait_seconds, 1 if remote else 0.02, clock, sleep)
    print(f"Conformance wait budget: {wait_seconds} s", file=stream)
    job = uuid4().hex
    failed = False
    fixtures = module_root() / FIXTURES
    for vector in read_json(fixtures / "vectors.json"):
        try:
            if vector["kind"] == "identity":
                validate("unit", vector["unit"])
                if unit_id(vector["unit"]) != vector["unit"]["unit_id"]:
                    raise VectorFailure("unit ID derivation differs")
            else:
                with tempfile.TemporaryDirectory(prefix="sew-conformance-") as tmp:
                    _lifecycle(kernel, vector, Path(tmp).resolve(), controls, job, wait)
        except _VECTOR_ERRORS as exc:
            print(f"FAIL {vector['name']} ({_failure_reason(exc)})", file=stream)
            failed = True
        else:
            print(f"PASS {vector['name']}", file=stream)
    return int(failed)
