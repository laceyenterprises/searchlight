"""Drive the portable fixture vectors through a kernel's public operations."""

from __future__ import annotations

import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

from ..catalog import module_root
from .contract import KernelError, read_json, unit_id, validate, write_bundle
from .fixture import FIXTURES, control_path
from .protocol import CommandKernel, check_description


class VectorFailure(Exception):
    pass


def _matches(value, expected):
    return all(key in value and value[key] == item for key, item in expected.items())


def _wait(read, matches, description, *, interval=0.02):
    deadline = time.monotonic() + 20
    while True:
        value = read()
        if matches(value):
            return value
        if time.monotonic() >= deadline:
            raise VectorFailure(description)
        time.sleep(interval)


def _lifecycle(kernel, vector, root, controls, job):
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
        _steps(kernel, vector, root, controls, units, submitted)
    except Exception:
        for uid, (unit, attempts) in submitted.items():
            with suppress(Exception):
                kernel.cancel(app, uid)
            for attempt in attempts:
                marker = control_path(controls, unit, attempt, "finish")
                with suppress(OSError):
                    marker.parent.mkdir(parents=True, exist_ok=True)
                    marker.touch()
        raise


def _steps(kernel, vector, root, controls, units, submitted):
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
                _wait(marker.exists, bool, f"timed out waiting for {step['signal']}")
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
                response = kernel.submit(latest, bundle, **retry)
                _, attempts = submitted.setdefault(uid, (unit, set()))
                attempt = response.get("attempt")
                if type(attempt) is int and attempt >= 1:
                    attempts.add(attempt)
            elif op == "observe":

                def observe():
                    state = kernel.observe(app, uid)
                    validate("state", state)
                    if state["unit_id"] != uid:
                        raise VectorFailure("wrong unit ID")
                    return state

                response = (
                    _wait(
                        observe,
                        lambda state: _matches(state, expected),
                        f"timed out waiting for {expected}",
                        interval=0.5 if isinstance(kernel, CommandKernel) else 0.02,
                    )
                    if step.get("wait")
                    else observe()
                )
            elif op == "cancel":
                response = kernel.cancel(app, uid)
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
        if not _matches(response, expected):
            raise VectorFailure(
                f"step {index + 1} {op} returned unexpected state or Result fields"
            )


def conformance(kernel, controls: Path, *, stream=None) -> int:
    stream = sys.stdout if stream is None else stream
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
                    _lifecycle(kernel, vector, Path(tmp).resolve(), controls, job)
        except VectorFailure as exc:
            print(f"FAIL {vector['name']} ({exc})", file=stream)
            failed = True
        except (KernelError, OSError, TypeError, ValueError):
            print(
                f"FAIL {vector['name']} (invalid response or fixture files)",
                file=stream,
            )
            failed = True
        else:
            print(f"PASS {vector['name']}", file=stream)
    return int(failed)
