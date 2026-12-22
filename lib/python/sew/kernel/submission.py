"""Shared per-app submission window for callers planning bench units."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from .contract import TERMINAL, KernelError
from .protocol import Kernel, check_description


@dataclass(frozen=True)
class PlannedUnit:
    unit: dict
    bundle_dir: Path
    out_dir: Path
    retry_after_attempt: int | None = None


def run_units(
    kernel: Kernel,
    app: str,
    planned: Iterable[PlannedUnit],
    *,
    clock=time.monotonic,
    sleep=time.sleep,
    poll_seconds: float = 1,
) -> Iterator[tuple[PlannedUnit, dict]]:
    """Yield each unit's terminal Result; holds continue occupying a slot."""
    description = kernel.describe(app)
    check_description(description)
    cap = description["limits"]["max_inflight"]
    pending = deque(planned)
    ids = [item.unit["unit_id"] for item in pending]
    if any(item.unit["app"] != app for item in pending) or len(ids) != len(set(ids)):
        raise KernelError(
            "invalid_request", "Planned units must have distinct IDs in one app."
        )
    if poll_seconds <= 0:
        raise ValueError("poll_seconds must be positive")
    inflight: dict[str, tuple[PlannedUnit, dict]] = {}
    retry_at = None
    backoff = 30
    while pending or inflight:
        for uid, (item, state) in list(inflight.items()):
            if state["status"] not in TERMINAL:
                state = kernel.observe(app, uid)
                inflight[uid] = item, state
                if state["status"] in TERMINAL:
                    retry_at = None  # Admission can proceed before the Result arrives.
            if state["status"] not in TERMINAL:
                continue
            try:
                result = kernel.collect(app, uid, item.out_dir)
            except KernelError as exc:
                if exc.code != "result_unavailable":
                    raise
                continue
            if result["attempt"] != state["attempt"]:
                inflight[uid] = item, kernel.observe(app, uid)
                continue
            del inflight[uid]
            yield item, result

        active = sum(state["status"] not in TERMINAL for _, state in inflight.values())
        admitted = False
        while (
            pending
            and (cap is None or active < cap)
            and (retry_at is None or clock() >= retry_at)
        ):
            item = pending[0]
            retry = (
                {}
                if item.retry_after_attempt is None
                else {"retry_after_attempt": item.retry_after_attempt}
            )
            try:
                state = kernel.submit(item.unit, item.bundle_dir, **retry)
            except KernelError as exc:
                if exc.code != "at_capacity":
                    raise
                delay = exc.retry_after_seconds
                if delay is None:
                    delay, backoff = backoff, min(backoff * 2, 300)
                retry_at = clock() + delay
                break
            pending.popleft()
            inflight[item.unit["unit_id"]] = item, state
            active += state["status"] not in TERMINAL
            retry_at, backoff = None, 30
            admitted = True

        if admitted:
            continue
        if inflight or pending:
            delay = poll_seconds
            if pending and retry_at is not None and (cap is None or active < cap):
                until_retry = max(0, retry_at - clock())
                delay = min(delay, until_retry) if inflight else until_retry
            sleep(delay)
