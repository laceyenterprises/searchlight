"""Typed failures, separate start-up and fetch deadlines, and retries for page capture.

Insight page capture and the persona page reader both fetch inside a disposable
child Python process, so a stalled DNS lookup or a trickling body cannot keep a
run alive. This module is the part they share. It changes how a failure is
classified, retried and bounded. It never changes what a captured page contains.

Child protocol: the child imports its modules, writes ``ready`` on its own line,
reads the URL from stdin, and writes one JSON document. The parent starts the
fetch clock when it reads the ready line, so a slow interpreter start-up under
host load is not counted as a slow site. An expected network failure is a typed
JSON result and exit code 0. Any other exception exits non-zero. Guarded workers
use line-framed input and wait for parent approval before fetching each URL.
"""

from __future__ import annotations

import errno
import json
import os
import random
import re
import selectors
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any
from urllib.error import HTTPError, URLError

from . import load_gate
from .gap.calibrate import SourceAddressRefused, SourceTooLarge

STARTUP_SECONDS = 30.0
FETCH_SECONDS = 30.0
RETRY_DELAYS = (2.0, 8.0)  # Two more attempts after the first, with these backoffs.
PAGE_BUDGET_SECONDS = 120.0
DETAIL_CHARS = 200
READY = b"ready"
GUARD = b"guard "
ADDRESS_MESSAGE = "source must resolve only to public addresses"


@dataclass
class _CaptureWindow:
    page_deadline: float
    stop_at: float
    keep_going: Callable[[], bool] | None

    @property
    def deadline(self) -> float:
        return min(self.page_deadline, self.stop_at)

    def closed(self) -> bool:
        return monotonic() >= self.stop_at or (
            self.keep_going is not None and not self.keep_going()
        )


_window: ContextVar[_CaptureWindow | None] = ContextVar("capture_window", default=None)

TRANSIENT_REASONS = frozenset(
    {
        "capture_worker_failed",
        "capture_worker_timeout",
        "connection_failed",
        "fetch_timeout",
        "http_429",
        "http_5xx",
    }
)
_HTTP_5XX = re.compile(r"http_5[0-9]{2}")
_CONNECTION_ERRNOS = frozenset(
    {
        errno.ECONNREFUSED,
        errno.ECONNRESET,
        errno.ECONNABORTED,
        errno.EHOSTUNREACH,
        errno.ENETUNREACH,
        errno.ENETDOWN,
        errno.EHOSTDOWN,
        errno.EPIPE,
    }
)


class CaptureFailure(Exception):
    """An expected failure that a capture raises with its typed reason."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def http_failure_reason(code: int) -> str | None:
    """``http_429`` or ``http_5xx`` for a status that can pass; ``None`` otherwise."""
    return "http_429" if code == 429 else "http_5xx" if 500 <= code <= 599 else None


def is_transient(reason: str | None) -> bool:
    return bool(reason) and (
        reason in TRANSIENT_REASONS or bool(_HTTP_5XX.fullmatch(reason))
    )


def monotonic() -> float:
    return time.monotonic()


def sleep(seconds: float) -> None:
    time.sleep(seconds)


def jitter(seconds: float) -> float:
    return seconds * random.uniform(0.75, 1.25)


def classify_failure(exc: BaseException) -> str | None:
    """The typed reason for an expected network failure, else ``None`` (unexpected)."""
    if isinstance(exc, CaptureFailure):
        return exc.reason
    if isinstance(exc, HTTPError):
        return None  # The capture code reads the status itself.
    if isinstance(exc, SourceTooLarge):
        return "source_too_large"
    if isinstance(exc, SourceAddressRefused):
        return "connection_failed" if exc.unresolved else "blocked_address"
    if isinstance(exc, ValueError) and str(exc).startswith(ADDRESS_MESSAGE):
        return "blocked_address"
    if isinstance(exc, URLError):
        reason = exc.reason
        return classify_failure(reason) if isinstance(reason, BaseException) else None
    if isinstance(exc, (ssl.SSLError, ssl.CertificateError)):
        return "tls_error"
    if isinstance(exc, (socket.gaierror, socket.herror, ConnectionError)):
        return "connection_failed"
    if isinstance(exc, TimeoutError):  # Includes socket.timeout.
        return "fetch_timeout"
    if isinstance(exc, OSError) and exc.errno in _CONNECTION_ERRNOS:
        return "connection_failed"
    return None


_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>)\]]+")


def _bare_url(match: re.Match) -> str:
    url = re.sub(r"^([A-Za-z][A-Za-z0-9+.-]*://)[^/@\s]*@", r"\1", match.group(0))
    return re.split(r"[?#]", url, maxsplit=1)[0]


def scrub_line(text: str | bytes | None) -> str | None:
    """The last non-empty line of ``text``, without URL userinfo or query, capped."""
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if not lines:
        return None
    line = "".join(ch for ch in _URL.sub(_bare_url, lines[-1]) if ch.isprintable())
    return line[:DETAIL_CHARS] or None


def serve(
    work: Callable[..., Any], failure: Callable[[str], Any], *, guarded=False
) -> None:
    """Run in the capture child: report ready, then ``work`` on the URL from stdin."""
    out = sys.stdout.buffer
    out.write(READY + b"\n")
    out.flush()

    def check_target(target):
        out.write(GUARD + json.dumps(target).encode("utf-8") + b"\n")
        out.flush()
        if sys.stdin.buffer.readline() != b"ok\n":
            raise CaptureFailure("blocked_url")

    try:
        if guarded:
            url = json.loads(sys.stdin.buffer.readline())
            output = work(url, guard=check_target)
        else:
            url = sys.stdin.buffer.read().decode("utf-8")
            output = work(url)
    except Exception as exc:
        reason = classify_failure(exc)
        if reason is None:
            out.write(json.dumps({"worker_error": type(exc).__name__}).encode("utf-8"))
            out.flush()
            traceback.print_exc()
            sys.exit(1)
        output = failure(reason)
    out.write(json.dumps(output).encode("utf-8"))
    out.flush()


@dataclass
class ChildResult:
    payload: bytes | None = None  # Everything after the ready line, on a clean exit.
    reason: str | None = None  # A typed failure of the worker itself.
    error: str | None = None
    detail: str | None = None

    def failure(self) -> dict[str, str]:
        return {
            key: value
            for key, value in (
                ("reason", self.reason),
                ("error", self.error),
                ("detail", self.detail),
            )
            if value
        }


_EXCEPTION_LINE = re.compile(
    r"^(?:[\w.]+\.)?([A-Za-z_]\w*(?:Error|Exception|Exit|Interrupt)):"
)


def _stderr_tail(stream) -> bytes:
    try:
        stream.seek(0, os.SEEK_END)
        stream.seek(max(0, stream.tell() - 4096))
        return stream.read()
    except (OSError, ValueError):
        return b""


def _worker_failed(code: int | None, stdout: bytes, stderr: bytes) -> ChildResult:
    detail = scrub_line(stderr)
    error = None
    try:
        error = json.loads(stdout or b"{}")["worker_error"]
    except (ValueError, KeyError, TypeError):
        pass
    if not isinstance(error, str):
        match = _EXCEPTION_LINE.match(detail or "")
        error = match[1] if match else f"exit_{code}"
    return ChildResult(reason="capture_worker_failed", error=error, detail=detail)


def _spawn_failed(exc: OSError) -> ChildResult:
    name = errno.errorcode.get(exc.errno, "unknown") if exc.errno else "unknown"
    return ChildResult(reason="capture_worker_failed", error="OSError", detail=name)


def _send_url(proc, url: str) -> None:
    try:
        proc.stdin.write(url.encode("utf-8"))
    except OSError:
        pass  # The child already exited; its exit status says why.
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass


def _write_before(fd: int, data: bytes, stop_at: float) -> bool:
    remaining = memoryview(data)
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_WRITE)
        while remaining:
            timeout = stop_at - monotonic()
            if timeout <= 0 or not selector.select(timeout):
                return False
            try:
                remaining = remaining[os.write(fd, remaining) :]
            except BlockingIOError:
                continue
    return True


def _supervise(
    proc, stderr, url, startup_seconds, fetch_seconds, window, guard
) -> ChildResult:
    fd = proc.stdout.fileno()
    buffer, ready_at, started = bytearray(), None, monotonic()
    window_end = window.deadline if window is not None else float("inf")

    def deadline() -> float:
        stage_end = (
            started + startup_seconds if ready_at is None else ready_at + fetch_seconds
        )
        return min(stage_end, window_end)

    def timed_out() -> ChildResult:
        reason = "capture_worker_timeout" if ready_at is None else "fetch_timeout"
        return ChildResult(reason=reason)

    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while True:
            remaining = deadline() - monotonic()
            if remaining <= 0:
                return timed_out()
            if not selector.select(min(remaining, 1.0)):
                continue
            chunk = os.read(fd, 1 << 16)
            if not chunk:
                break
            buffer += chunk
            if ready_at is None and (end := buffer.find(b"\n")) >= 0:
                ready_at = monotonic()
                if ready_at >= min(started + startup_seconds, window_end):
                    return ChildResult(reason="capture_worker_timeout")
                del buffer[: end + 1]
                if window is not None and window.closed():
                    return ChildResult(reason="observation_day_ended")
                if guard is None:
                    _send_url(proc, url)
                else:
                    message = json.dumps(url).encode("utf-8") + b"\n"
                    stdin = proc.stdin.fileno()
                    os.set_blocking(stdin, False)
                    try:
                        if not _write_before(stdin, message, deadline()):
                            return timed_out()
                    except OSError:
                        return ChildResult(reason="capture_worker_failed")
            if guard is not None and ready_at is not None and buffer.startswith(GUARD):
                end = buffer.find(b"\n")
                if end >= 0:
                    try:
                        target = json.loads(buffer[len(GUARD) : end])
                        if not isinstance(target, str):
                            raise ValueError("invalid guard target")
                    except ValueError:
                        return ChildResult(reason="capture_worker_failed")
                    guard(target)
                    if monotonic() >= deadline():
                        return timed_out()
                    del buffer[: end + 1]
                    try:
                        os.write(proc.stdin.fileno(), b"ok\n")
                    except OSError:
                        return ChildResult(reason="capture_worker_failed")
    try:
        code = proc.wait(timeout=max(0.0, deadline() - monotonic()))
    except subprocess.TimeoutExpired:
        return timed_out()
    if monotonic() >= deadline():
        return timed_out()
    if code == 0:
        return ChildResult(payload=bytes(buffer))
    if guard is not None:
        return ChildResult(reason="capture_worker_failed")
    return _worker_failed(code, bytes(buffer), _stderr_tail(stderr))


def run_child(
    command: list[str],
    url: str,
    *,
    startup_seconds: float = STARTUP_SECONDS,
    fetch_seconds: float = FETCH_SECONDS,
    guard: Callable[[str], None] | None = None,
) -> ChildResult:
    """Run one capture child. A timed-out child is killed and reaped before returning."""
    window = _window.get()
    if window is None:
        load_gate.wait()
    else:
        waited = load_gate.wait(
            window.closed, max_wait_seconds=max(0.0, window.stop_at - monotonic())
        )
        window.page_deadline += waited
    try:
        stderr = tempfile.TemporaryFile() if guard is None else None
    except OSError as exc:
        return _spawn_failed(exc)
    try:
        if window is not None:
            if window.closed():
                return ChildResult(reason="observation_day_ended")
            if monotonic() >= window.deadline:
                return ChildResult(reason="capture_worker_timeout")
        try:
            proc = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr if stderr is not None else subprocess.DEVNULL,
            )
        except OSError as exc:
            return _spawn_failed(exc)
        try:
            return _supervise(
                proc, stderr, url, startup_seconds, fetch_seconds, window, guard
            )
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            proc.stdin.close()
            proc.stdout.close()
    finally:
        if stderr is not None:
            stderr.close()


def with_retries(
    attempt: Callable[[], Any],
    reason_of: Callable[[Any], str | None],
    *,
    keep_going: Callable[[], bool] | None = None,
    delays: tuple[float, ...] = RETRY_DELAYS,
    budget: float = PAGE_BUDGET_SECONDS,
    stop_at: float = float("inf"),
) -> tuple[Any, int, list[str]]:
    """Run ``attempt`` again, with backoff, while it fails with a transient reason.

    Returns the last result, the attempt count and the reason of each failed
    attempt. A permanent outcome is never retried. The loop gives up when the
    page has used ``budget`` seconds, or when ``keep_going`` turns false.
    """
    window = _CaptureWindow(monotonic() + budget, stop_at, keep_going)
    token = _window.set(window)
    reasons, attempts = [], 0
    try:
        while True:
            result = attempt()
            attempts += 1
            reason = reason_of(result)
            if reason is not None:
                reasons.append(reason)
            if not is_transient(reason) or attempts > len(delays):
                return result, attempts, reasons
            wait = jitter(delays[attempts - 1])
            if window.closed() or monotonic() + wait >= window.deadline:
                return result, attempts, reasons
            sleep(wait)
            if window.closed() or monotonic() >= window.deadline:
                return result, attempts, reasons
    finally:
        _window.reset(token)
