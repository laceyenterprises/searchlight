"""Shared per-app submission window for callers planning bench units."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from .contract import TERMINAL, KernelError, parse_timestamp
from .protocol import CommandKernel, Kernel, check_description


TRANSIENT_READ_ERRORS = frozenset({"internal_error", "result_unavailable"})


class UnitSubmissionRejected(KernelError):
    """An invalid request returned by the submit operation itself."""


@dataclass(frozen=True)
class PlannedUnit:
    unit: dict
    bundle_dir: Path
    out_dir: Path
    retry_after_attempt: int | None = None
    observed: dict | None = None


@dataclass
class _Poll:
    item: PlannedUnit
    state: dict
    due: float = 0
    hold_delay: float = 0
    errors: int = 0
    checkpoint_attempt: int = 0
    mismatched_state: dict | None = None
    mismatches: int = 0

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


def _error_delay(interval, errors):
    return min(max(1, interval) * 2**errors, 30)


def retry_internal_error(
    operation, *args, sleep=time.sleep, poll_seconds=1, codes=("internal_error",)
):
    """Retry a synchronous kernel read with the submission backoff."""
    for errors in range(4):
        try:
            return operation(*args)
        except KernelError as exc:
            if exc.code not in codes or errors == 3:
                raise
            sleep(_error_delay(poll_seconds, errors))


def run_units(
    kernel: Kernel,
    app: str,
    planned: Iterable[PlannedUnit],
    *,
    clock=time.monotonic,
    sleep=time.sleep,
    wall_clock=time.time,
    poll_seconds: float | None = None,
    on_state=None,
    on_checkpoint=None,
    before_submit=None,
) -> Iterator[tuple[PlannedUnit, dict]]:
    """Yield each unit's terminal Result; holds continue occupying a slot."""
    if poll_seconds is None:
        poll_seconds = 5 if isinstance(kernel, CommandKernel) else 1
    description = retry_internal_error(
        kernel.describe, app, sleep=sleep, poll_seconds=poll_seconds
    )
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
    submit_errors, submit_due = 0, 0
    submit_uncertain = False
    while pending or inflight:
        for uid, poll in list(inflight.items()):
            if clock() < poll.due:
                continue
            try:
                if poll.state["status"] not in TERMINAL:
                    state = kernel.observe(app, uid)
                    unchanged = state == poll.state
                    poll.state, poll.errors = state, 0
                    if state != poll.mismatched_state:
                        poll.mismatched_state, poll.mismatches = None, 0
                    if not unchanged and on_state is not None:
                        on_state(poll.item, state)
                    if state["status"] in TERMINAL:
                        retry_at = None  # Admission can proceed before collection.
                    else:
                        if (
                            on_checkpoint is not None
                            and state["status"] == "held"
                            and state["attempt"] != poll.checkpoint_attempt
                        ):
                            try:
                                held = kernel.collect(app, uid, poll.item.out_dir)
                            except KernelError as exc:
                                if exc.code != "result_unavailable":
                                    raise
                            else:
                                if (held["status"], held["attempt"]) == (
                                    "held",
                                    state["attempt"],
                                ):
                                    on_checkpoint(poll.item, held)
                                    poll.checkpoint_attempt = state["attempt"]
                        poll.schedule(
                            clock(), wall_clock(), poll_seconds, unchanged=unchanged
                        )
                        continue
                result = kernel.collect(app, uid, poll.item.out_dir)
            except KernelError as exc:
                if poll.errors >= 3 or exc.code not in TRANSIENT_READ_ERRORS:
                    raise
                poll.due = clock() + _error_delay(poll_seconds, poll.errors)
                poll.errors += 1
                continue
            if (
                result["attempt"] != poll.state["attempt"]
                or result["status"] != poll.state["status"]
            ):
                # Refresh State before accepting any Result from a different attempt.
                if poll.mismatched_state != poll.state:
                    poll.mismatched_state, poll.mismatches = poll.state, 0
                if poll.mismatches >= 3:
                    raise KernelError(
                        "result_unavailable", "Result does not match terminal State."
                    )
                poll.due = clock() + _error_delay(poll_seconds, poll.mismatches)
                poll.mismatches += 1
                poll.state = {"status": "queued"}
                poll.errors = 0
                continue
            del inflight[uid]
            yield poll.item, result

        active = sum(poll.state["status"] not in TERMINAL for poll in inflight.values())
        admitted = False
        while (
            pending
            and (cap is None or active < cap)
            and clock() >= submit_due
            and (retry_at is None or clock() >= retry_at)
        ):
            item = pending[0]
            retry = (
                {}
                if item.retry_after_attempt is None
                else {"retry_after_attempt": item.retry_after_attempt}
            )
            state = item.observed
            if state is None:
                if before_submit is not None:
                    before_submit(item)
                    clock()
                try:
                    state = kernel.submit(item.unit, item.bundle_dir, **retry)
                except KernelError as exc:
                    if exc.code == "internal_error":
                        submit_uncertain = True
                        if submit_errors < 3:
                            submit_due = clock() + _error_delay(
                                poll_seconds, submit_errors
                            )
                            submit_errors += 1
                            break
                    if exc.code == "at_capacity":
                        submit_errors, submit_due = 0, 0
                        delay = exc.retry_after_seconds
                        if not delay:
                            delay, backoff = backoff, min(backoff * 2, 300)
                        retry_at = clock() + delay
                        break
                    if submit_uncertain:
                        # A later refusal cannot establish whether the first
                        # submission ran. Recover by ID before reporting failure.
                        try:
                            state = retry_internal_error(
                                kernel.observe,
                                app,
                                item.unit["unit_id"],
                                sleep=sleep,
                                poll_seconds=poll_seconds,
                                codes=TRANSIENT_READ_ERRORS,
                            )
                        except KernelError as read_error:
                            if read_error.code in TRANSIENT_READ_ERRORS:
                                raise
                            raise KernelError(
                                "submission_unconfirmed",
                                "The kernel could not confirm an earlier submission.",
                            ) from read_error
                        if (
                            item.retry_after_attempt is not None
                            and state["attempt"] <= item.retry_after_attempt
                        ):
                            raise KernelError(
                                "submission_unconfirmed",
                                "Only an earlier attempt is visible.",
                            )
                    elif exc.code == "invalid_request":
                        raise UnitSubmissionRejected(exc.code, str(exc)) from exc
                    else:
                        raise
            submit_errors, submit_due = 0, 0
            submit_uncertain = False
            pending.popleft()
            poll = inflight[item.unit["unit_id"]] = _Poll(item, state)
            if on_state is not None:
                on_state(item, state)
            if state["status"] == "held":
                poll.schedule(clock(), wall_clock(), poll_seconds)
            active += state["status"] not in TERMINAL
            retry_at, backoff = None, 30
            admitted = True

        if admitted:
            continue
        deadlines = [poll.due for poll in inflight.values()]
        if (
            pending
            and (submit_due or retry_at is not None)
            and (cap is None or active < cap)
        ):
            deadlines.append(max(submit_due, retry_at or 0))
        if deadlines:
            sleep(max(0, min(deadlines) - clock()))
