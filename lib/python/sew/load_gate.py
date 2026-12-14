"""Optional host-load backpressure for the benches.

With ``--max-load L`` a worker checks the 1-minute load average before it starts
a capture child, a harness judge call or a native arm. Above ``L`` it waits in
15-second steps until the load drops or ``--load-wait-seconds`` has passed, then
goes ahead: load never fails a run. With no limit installed nothing is read.
"""

from __future__ import annotations

import contextlib
import math
import os
import sys
import threading
import time
from collections.abc import Callable, Iterator

STEP_SECONDS = 15.0
DEFAULT_WAIT_SECONDS = 900.0


class _Gate:
    def __init__(self, max_load, wait_seconds, clock, sleep, getloadavg, log):
        self.max_load, self.wait_seconds = max_load, wait_seconds
        self.clock, self.sleep, self.log = clock, sleep, log
        self.getloadavg = getloadavg
        self.waited = 0.0
        self._lock = threading.Lock()
        self._announced = False

    def _load(self) -> float:
        try:
            return float((self.getloadavg or os.getloadavg)()[0])
        except (OSError, AttributeError):
            return 0.0  # A host that reports no load cannot be waited on.

    def wait(self, stop: Callable[[], bool] | None, max_wait_seconds: float) -> float:
        load = self._load()
        if load <= self.max_load:
            return 0.0
        with self._lock:
            first, self._announced = not self._announced, True
        if first:
            self.log(
                f"host load {load:.1f} is above --max-load {self.max_load:g}; "
                f"waiting up to {self.wait_seconds:g}s per worker step"
            )
        started = self.clock()
        deadline = started + min(self.wait_seconds, max_wait_seconds)
        while not (stop is not None and stop()):
            remaining = deadline - self.clock()
            if remaining <= 0:
                break
            self.sleep(min(STEP_SECONDS, remaining))
            if self._load() <= self.max_load:
                break
        elapsed = max(0.0, self.clock() - started)
        with self._lock:
            self.waited += elapsed
        return elapsed


_gate: _Gate | None = None
_stop: Callable[[], bool] | None = None


def wait(
    stop: Callable[[], bool] | None = None, *, max_wait_seconds: float = math.inf
) -> float:
    """Wait while the host is over the installed limit; seconds waited (0 if unset)."""
    gate = _gate
    return 0.0 if gate is None else gate.wait(stop or _stop, max_wait_seconds)


def _log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def validate(
    max_load: float | None, wait_seconds: float = DEFAULT_WAIT_SECONDS
) -> None:
    if max_load is not None and (not math.isfinite(max_load) or max_load <= 0):
        raise ValueError("--max-load must be a finite, positive load average")
    if not math.isfinite(wait_seconds) or wait_seconds < 0:
        raise ValueError("--load-wait-seconds must be finite and not negative")


@contextlib.contextmanager
def installed(
    max_load: float | None,
    wait_seconds: float = DEFAULT_WAIT_SECONDS,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    getloadavg: Callable[[], tuple[float, float, float]] | None = None,
    log: Callable[[str], None] = _log,
) -> Iterator[_Gate | None]:
    """Gate every worker step in the block; ``None`` leaves behaviour unchanged."""
    global _gate
    validate(max_load, wait_seconds)
    if max_load is None:
        yield None
        return
    gate = _Gate(max_load, wait_seconds, clock, sleep, getloadavg, log)
    previous, _gate = _gate, gate
    try:
        yield gate
    finally:
        _gate = previous
        if gate.waited:
            log(f"waited {gate.waited:.0f}s in total for host load")


@contextlib.contextmanager
def stop_when(stop: Callable[[], bool]) -> Iterator[None]:
    """End every wait early once ``stop()`` is true (a persona observation day)."""
    global _stop
    previous, _stop = _stop, stop
    try:
        yield
    finally:
        _stop = previous
