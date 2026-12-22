"""Shared per-app submission window for callers planning bench units."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from .contract import TERMINAL, KernelError, parse_timestamp
from .protocol import Kernel, check_description


@dataclass(frozen=True)
class PlannedUnit:
    unit: dict
    bundle_dir: Path
    out_dir: Path
    retry_after_attempt: int | None = None


@dataclass
class _Poll:
    item: PlannedUnit
    state: dict
    due: float = 0
    hold_delay: float = 0
    errors: int = 0

    def schedule(self, now, wall_now, interval, *, unchanged=False):
        self.hold_delay = (
            0
            if self.state["status"] != "held"
            else min(
                max(interval * 2, self.hold_delay * 2 if unchanged else 0),
                max(interval, 60),
            )
        )
        delay = self.hold_delay or interval
        if self.state["status"] == "held" and (reset := self.state.get("retry_at")):
            until_reset = parse_timestamp(reset).timestamp() - wall_now
            if until_reset > 0:
                delay = max(interval, min(until_reset, max(interval, 60)))
        self.due = now + delay


def run_units(
    kernel: Kernel,
    app: str,
    planned: Iterable[PlannedUnit],
    *,
    clock=time.monotonic,
    sleep=time.sleep,
    wall_clock=time.time,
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
    inflight: dict[str, _Poll] = {}
    retry_at = None
    backoff = 30
    while pending or inflight:
        for uid, poll in list(inflight.items()):
            if clock() < poll.due:
                continue
            try:
                if poll.state["status"] not in TERMINAL:
                    state = kernel.observe(app, uid)
                    unchanged = state == poll.state
                    poll.state, poll.errors = state, 0
                    if state["status"] in TERMINAL:
                        retry_at = None  # Admission can proceed before collection.
                    else:
                        poll.schedule(
                            clock(), wall_clock(), poll_seconds, unchanged=unchanged
                        )
                        continue
                result = kernel.collect(app, uid, poll.item.out_dir)
            except KernelError as exc:
                if (
                    exc.code == "result_unavailable"
                    and poll.state["status"] in TERMINAL
                ):
                    poll.errors = 0
                    poll.due = clock() + poll_seconds
                elif exc.code == "internal_error" and poll.errors < 3:
                    poll.due = clock() + min(max(1, poll_seconds) * 2**poll.errors, 30)
                    poll.errors += 1
                else:
                    raise
                continue
            if result["attempt"] != poll.state["attempt"]:
                # Refresh State before accepting any Result from a different attempt.
                poll.state = {"status": "queued"}
                poll.errors = 0
                poll.due = clock() + poll_seconds
                continue
            del inflight[uid]
            yield poll.item, result

        active = sum(poll.state["status"] not in TERMINAL for poll in inflight.values())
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
                if not delay:
                    delay, backoff = backoff, min(backoff * 2, 300)
                retry_at = clock() + delay
                break
            pending.popleft()
            poll = inflight[item.unit["unit_id"]] = _Poll(item, state)
            if state["status"] == "held":
                poll.schedule(clock(), wall_clock(), poll_seconds)
            active += state["status"] not in TERMINAL
            retry_at, backoff = None, 30
            admitted = True

        if admitted:
            continue
        deadlines = [poll.due for poll in inflight.values()]
        if pending and retry_at is not None and (cap is None or active < cap):
            deadlines.append(retry_at)
        if deadlines:
            sleep(max(0, min(deadlines) - clock()))
