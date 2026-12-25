"""The app-scoped work-unit/v1 kernel interface and remote adapters."""

from __future__ import annotations

import json
import logging
import shlex
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

from ..host import get_host
from ..live_harness import scrub_text
from .contract import (
    CONTRACT,
    ERROR_CODES,
    MATERIALIZATION_FAILED,
    KernelError,
    decode_json,
    validate,
)


class Kernel(Protocol):
    def submit(
        self, unit: dict, bundle_dir: Path, retry_after_attempt: int | None = None
    ) -> dict: ...
    def observe(self, app: str, unit_id: str) -> dict: ...
    def collect(self, app: str, unit_id: str, out_dir: Path) -> dict: ...
    def cancel(self, app: str, unit_id: str) -> dict: ...
    def describe(self, app: str | None = None) -> dict: ...


def _legacy_materialization_failure(code, message):
    return code == "invalid_request" and message == MATERIALIZATION_FAILED


class HostKernel:
    def __init__(self, host=None):
        host = get_host() if host is None else host
        factory = getattr(host, "kernel", None)
        self._kernel: Kernel | None = factory() if callable(factory) else None
        if self._kernel is None:
            raise KernelError(
                "invalid_request",
                "The resolved host does not provide a work-unit kernel.",
            )

    def submit(self, unit, bundle_dir, retry_after_attempt=None):
        retry = (
            {}
            if retry_after_attempt is None
            else {"retry_after_attempt": retry_after_attempt}
        )
        return self._kernel.submit(unit=unit, bundle_dir=bundle_dir, **retry)

    def observe(self, app, unit_id):
        return self._kernel.observe(app=app, unit_id=unit_id)

    def collect(self, app, unit_id, out_dir):
        try:
            return self._kernel.collect(app=app, unit_id=unit_id, out_dir=out_dir)
        except KernelError as exc:
            # Older kernels used invalid_request for output write failures.
            if _legacy_materialization_failure(exc.code, str(exc)):
                raise KernelError(
                    "result_unavailable", MATERIALIZATION_FAILED
                ) from None
            raise

    def cancel(self, app, unit_id):
        return self._kernel.cancel(app=app, unit_id=unit_id)

    def describe(self, app=None):
        return (
            self._kernel.describe() if app is None else self._kernel.describe(app=app)
        )


class CommandKernel:
    def __init__(self, command: str | Sequence[str], *, timeout_seconds: float = 60):
        try:
            self._command = tuple(
                shlex.split(command) if isinstance(command, str) else command
            )
        except ValueError:
            raise KernelError(
                "invalid_request", "Invalid kernel command prefix."
            ) from None
        if not self._command or not self._command[0]:
            raise KernelError(
                "invalid_request", "Command kernel requires --kernel-command."
            )
        self._timeout_seconds = timeout_seconds

    def _request(self, op, **request):
        try:
            with tempfile.TemporaryFile() as stderr:
                try:
                    return self._exchange(op, request, stderr)
                except KernelError as exc:
                    if exc.code == "internal_error":
                        size = stderr.seek(0, 2)
                        stderr.seek(max(0, size - 8192))
                        tail = stderr.read().decode("utf-8", errors="replace")
                        if size > 8192:
                            tail = tail.partition("\n")[2]
                        if tail := scrub_text(tail).strip()[-1000:]:
                            logging.getLogger(__name__).warning(
                                "Command kernel %s stderr tail: %r", op, tail
                            )
                    raise
        except OSError:
            raise KernelError(
                "internal_error",
                f"Unable to capture command kernel diagnostics for {op}.",
            ) from None

    def _exchange(self, op, request, stderr):
        try:
            process = subprocess.run(
                [*self._command, op],
                input=json.dumps(request, ensure_ascii=False, allow_nan=False).encode(
                    "utf-8"
                ),
                stdout=subprocess.PIPE,
                stderr=stderr,
                timeout=self._timeout_seconds,
                check=False,
            )
            response = decode_json(process.stdout)
            if not isinstance(response, dict):
                raise ValueError
            if process.returncode == 1 and response.keys() == {"error"}:
                error = response["error"]
                code, message = error["code"], error["message"]
                delay = error.get("retry_after_seconds")
                extra = {"retry_after_seconds"} if code == "at_capacity" else set()
                if (
                    code not in ERROR_CODES
                    or not isinstance(message, str)
                    or set(error) - {"code", "message"} - extra
                    or (delay is not None and (type(delay) is not int or delay < 0))
                ):
                    raise ValueError
                if op == "collect" and _legacy_materialization_failure(code, message):
                    raise KernelError("result_unavailable", MATERIALIZATION_FAILED)
                raise KernelError(
                    code,
                    f"Command kernel returned {code} for {op}.",
                    retry_after_seconds=delay,
                )
            if process.returncode:
                raise ValueError
            if op == "describe":
                check_description(response)
            else:
                validate("result" if op == "collect" else "state", response)
                expected_id = request.get("unit_id") or request.get("unit", {}).get(
                    "unit_id"
                )
                if op != "collect" and response["unit_id"] != expected_id:
                    raise ValueError
            return response
        except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
            raise KernelError(
                "internal_error", f"Invalid command kernel response for {op}."
            ) from None

    def submit(self, unit, bundle_dir, retry_after_attempt=None):
        if not Path(bundle_dir).is_absolute():
            raise KernelError("invalid_request", "bundle_dir must be absolute.")
        retry = (
            {}
            if retry_after_attempt is None
            else {"retry_after_attempt": retry_after_attempt}
        )
        return self._request("submit", unit=unit, bundle_dir=str(bundle_dir), **retry)

    def observe(self, app, unit_id):
        return self._request("observe", app=app, unit_id=unit_id)

    def collect(self, app, unit_id, out_dir):
        if not Path(out_dir).is_absolute():
            raise KernelError("invalid_request", "out_dir must be absolute.")
        return self._request("collect", app=app, unit_id=unit_id, out_dir=str(out_dir))

    def cancel(self, app, unit_id):
        return self._request("cancel", app=app, unit_id=unit_id)

    def describe(self, app=None):
        return self._request("describe", **({} if app is None else {"app": app}))


def check_description(value):
    if (
        not isinstance(value, dict)
        or value.keys() != {"contract", "kernel", "limits"}
        or value["contract"] != CONTRACT
    ):
        raise ValueError("invalid kernel description")
    meta = value["kernel"]
    if (
        not isinstance(meta, dict)
        or meta.keys() != {"name", "version"}
        or any(not isinstance(item, str) or not item for item in meta.values())
    ):
        raise ValueError("invalid kernel metadata")
    limits = value["limits"]
    if not isinstance(limits, dict) or limits.keys() != {"max_inflight"}:
        raise ValueError("invalid kernel limits")
    cap = limits["max_inflight"]
    if cap is not None and (type(cap) is not int or cap < 1):
        raise ValueError("invalid max_inflight")
