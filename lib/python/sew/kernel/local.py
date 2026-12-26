"""Process-local work-unit scheduler with immutable per-attempt snapshots."""

from __future__ import annotations

import copy
import logging
import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event, RLock, Thread, current_thread

from ..host import HostUnavailable
from ..insight.receipts import _write_atomic
from ..judge_transport import HarnessJudgeTransport
from ..worker_classes import worker_class_sdk
from .contract import (
    CONTRACT,
    DIGEST,
    EXIT_CODES,
    MATERIALIZATION_FAILED,
    MAX_BUNDLE_BYTES,
    TERMINAL,
    KernelError,
    bundle_snapshot,
    decode_json,
    output_path,
    parse_timestamp,
    read_file,
    validate,
    validate_checkpoint,
    write_bundle,
)
from .fixture import control_path, registration, run_fixture, scenario_for
from .model import judge_model, retry_timestamp
from .runner import PROGRESS, RunnerStop, code_ref, result_for, run_bundle


def _retry_host(operation, *args, **kwargs):
    for delay in (0.1, 0.2):
        try:
            return operation(*args, **kwargs)
        except (TimeoutError, ConnectionError):
            time.sleep(delay)
    return operation(*args, **kwargs)


@dataclass
class _Unit:
    unit: dict
    files: dict[str, bytes]
    checkpoint: dict
    usage: list
    attempt: int = 1
    status: str = "queued"
    result: dict | None = None
    outputs: dict[str, bytes] = field(default_factory=dict)
    cancelled: Event = field(default_factory=Event)
    resumed_at: float = 0
    running_out: Path | None = None
    admission_hold: bool = False
    hold_delay: int = 30

    def state(self):
        state = {
            "unit_id": self.unit["unit_id"],
            "attempt": self.attempt,
            "status": self.status,
        }
        if self.admission_hold:
            state.update(reason="window_pacing", retry_at=None)
        elif self.status in {"held", "failed"}:
            state["reason"] = self.result["reason"]
            if self.status == "held":
                state["retry_at"] = self.result["retry_at"]
        return state

    def enqueue(self, unit):
        self.unit = unit
        self.attempt += 1
        self.cancelled = Event()
        self.running_out = None
        self.status = "queued"


class LocalKernel:
    """Run the registered Insight JSON batch and conformance apps in-process.

    The optional model factory supplies a transport for offline replay. Its
    worker-model map explicitly declares which pins that transport serves.
    """

    metadata = {"name": "Local", "version": "1"}

    def __init__(
        self,
        *,
        fixture_controls=None,
        model_factory=None,
        reply_by_digest=None,
        worker_models=None,
        max_inflight=4,
        wall_clock=time.time,
    ):
        if type(max_inflight) is not int or max_inflight < 1:
            raise ValueError("max_inflight must be a positive integer")
        self._max_inflight = max_inflight
        self._wall_clock = wall_clock
        self._units = {}
        self._lock = RLock()
        self._threads: dict[Thread, str] = {}
        self._scheduler = None
        self._wake = Event()
        self._temp = tempfile.TemporaryDirectory(prefix="sew-unit-")
        self._root = Path(self._temp.name).resolve()
        self._closed = False
        self._fixture = registration()
        self._controls = Path(
            fixture_controls
            or os.environ.get("WORK_UNIT_FIXTURE_CONTROL_DIR")
            or self._root / "controls"
        )
        self._model_factory = model_factory
        self._reply_by_digest = reply_by_digest
        self._worker_models = worker_models or {}
        self._ref = code_ref()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self):
        with self._lock:
            self._closed = True
            for entry in self._units.values():
                if entry.status not in TERMINAL:
                    if (
                        entry.status == "running"
                        and entry.unit["app"] == self._fixture["app"]
                    ):
                        release = control_path(
                            self._controls, entry.unit, entry.attempt, "finish"
                        )
                        release.parent.mkdir(parents=True, exist_ok=True)
                        release.touch()
                    self._cancel(entry)
            threads = list(self._threads)
            if self._scheduler is not None:
                threads.append(self._scheduler)
            self._wake.set()
        for thread in threads:
            thread.join()
        self._temp.cleanup()

    def _app(self, app):
        if self._closed:
            raise KernelError("internal_error", "The Local kernel is closed.")
        if app not in ("searchlight", self._fixture["app"]):
            raise KernelError("invalid_request", "A registered app is required.")
        return self._fixture if app == self._fixture["app"] else None

    def describe(self, app=None):
        fixture = self._app(app) if app is not None else None
        return {
            "contract": CONTRACT,
            "kernel": self.metadata.copy(),
            "limits": {
                "max_inflight": fixture["max_inflight"]
                if fixture
                else self._max_inflight
                if app
                else None
            },
        }

    def _worker(self, name, model):
        if self._model_factory is not None or self._reply_by_digest is not None:
            if model not in self._worker_models.get(name, ()):
                raise ValueError("worker class does not serve the pinned model")
            return None
        if name in HarnessJudgeTransport.SUPPORTED_HARNESSES:
            return name
        sdk = worker_class_sdk()
        facts = _retry_host(sdk.resolve_worker_class, name, model=model)
        harness = facts["harness"] if isinstance(facts, dict) else facts.harness
        if harness not in HarnessJudgeTransport.SUPPORTED_HARNESSES:
            raise ValueError("unsupported worker class harness")
        return harness

    def _model(self, unit, cancelled):
        if self._model_factory is not None:
            return self._model_factory(unit, cancelled)
        model = unit["model"]
        resolved = {}

        def credentials(name, harness):
            try:
                receipt = _retry_host(
                    worker_class_sdk().worker_class_auth,
                    [name],
                    model=model,
                    consumer=unit["app"],
                )
            except (HostUnavailable, TimeoutError, ConnectionError):
                raise RunnerStop("failed", "provider_unavailable") from None
            except Exception as exc:
                if type(exc).__name__ != "WorkerClassUnavailable":
                    raise
                reason = getattr(exc, "reasons", {}).get(name, "")
                if reason in {"at_floor", "exhausted", "usage_limit"}:
                    retry_at = retry_timestamp(getattr(exc, "earliest_reset_at", None))
                    raise RunnerStop(
                        "held", "provider_quota_exhausted", retry_at
                    ) from None
                raise RunnerStop("held", "sign_in_required") from None
            if (
                receipt.get("worker_class"),
                receipt.get("model"),
                receipt.get("harness"),
            ) != (name, model, harness):
                raise RunnerStop("failed", "runner_failure")
            return receipt

        def call(payload, tokens, seconds):
            started = time.monotonic()
            next_hold = None
            for name in unit["worker_classes"]:
                try:
                    if cancelled.is_set():
                        raise RunnerStop("cancelled")
                    try:
                        if name not in resolved:
                            resolved[name] = self._worker(name, model)
                        harness = resolved[name]
                    except (
                        HostUnavailable,
                        TimeoutError,
                        ConnectionError,
                        LookupError,
                        ValueError,
                    ) as exc:
                        if next_hold is not None:
                            logging.getLogger(__name__).warning(
                                "Could not resolve fallback worker class %s", name
                            )
                            continue
                        if isinstance(
                            exc, (HostUnavailable, TimeoutError, ConnectionError)
                        ):
                            raise RunnerStop("failed", "provider_unavailable") from None
                        raise
                    options = {}
                    if name != harness:
                        try:
                            receipt = credentials(name, harness)
                        except RunnerStop as stop:
                            if (
                                next_hold is None
                                or stop.reason != "provider_unavailable"
                            ):
                                raise
                            logging.getLogger(__name__).warning(
                                "Could not authenticate fallback worker class %s", name
                            )
                            continue
                        options = {
                            "harness_auth": "broker",
                            "worker_class_auth": lambda receipt=receipt: receipt,
                        }
                    if cancelled.is_set():
                        raise RunnerStop("cancelled")
                    remaining = seconds - (time.monotonic() - started)
                    if remaining <= 0:
                        raise RunnerStop("failed", "deadline_exceeded")
                    return judge_model(unit, harness, cancelled, **options)(
                        payload, tokens, remaining
                    )
                except RunnerStop as stop:
                    if stop.status != "held":
                        if (
                            next_hold is not None
                            and stop.status == "failed"
                            and stop.reason == "provider_unavailable"
                        ):
                            logging.getLogger(__name__).warning(
                                "Could not run fallback worker class %s", name
                            )
                            continue
                        raise
                    if next_hold is None or (
                        stop.retry_at is not None
                        and (
                            next_hold.retry_at is None
                            or parse_timestamp(stop.retry_at)
                            < parse_timestamp(next_hold.retry_at)
                        )
                    ):
                        next_hold = stop
            raise next_hold

        return call

    def _check_submit(self, unit, bundle_dir):
        validate("unit", unit)
        fixture = self._app(unit["app"])
        command = fixture["command"] if fixture else "insight-unit"
        if not fixture and self._ref is None:
            self._ref = code_ref()
            if self._ref is None:
                raise KernelError("internal_error", "Runner code ref is unavailable.")
        refs = fixture["allowed_code_refs"] if fixture else [self._ref]
        if unit["command"] != command or unit["code_ref"] not in refs:
            raise ValueError("unregistered command or code ref")
        classes = unit["worker_classes"]
        if fixture:
            if any(
                fixture["worker_classes"].get(name) != unit["model"] for name in classes
            ):
                raise ValueError("worker class does not serve the pinned model")
        else:
            if self._model_factory is None and self._reply_by_digest is None:
                # The runtime resolves fallbacks only when reached.
                classes = classes[:1]
            for name in classes:
                self._worker(name, unit["model"])
        cap = fixture["bundle_max_bytes"] if fixture else MAX_BUNDLE_BYTES
        checkpoint, usage, files = bundle_snapshot(unit, Path(bundle_dir), cap)
        if fixture and not isinstance(scenario_for(files), dict):
            raise ValueError("invalid fixture scenario")
        return checkpoint, usage, files

    def submit(self, unit, bundle_dir, retry_after_attempt=None):
        try:
            checkpoint, usage, files = self._check_submit(unit, bundle_dir)
        except (HostUnavailable, TimeoutError, ConnectionError):
            raise KernelError(
                "internal_error", "Worker class lookup is unavailable."
            ) from None
        except (LookupError, TypeError, OSError, ValueError):
            raise KernelError(
                "invalid_request", "Invalid unit, command policy or bundle."
            ) from None
        if retry_after_attempt is not None and (
            type(retry_after_attempt) is not int or retry_after_attempt < 1
        ):
            raise KernelError("invalid_request", "Invalid retry attempt.")
        unit = copy.deepcopy(unit)
        app = unit["app"]
        key = (app, unit["unit_id"])
        with self._lock:
            cap = self.describe(app)["limits"]["max_inflight"]
            current = self._units.get(key)
            if current is not None:
                if retry_after_attempt is None:
                    if any(
                        unit[field] != current.unit[field]
                        for field in ("budget", "worker_classes")
                    ):
                        raise KernelError(
                            "invalid_request",
                            "Changing budget or classes requires a terminal retry.",
                        )
                    return current.state()
                if retry_after_attempt < current.attempt:
                    return current.state()
            if retry_after_attempt is not None and (
                current is None
                or retry_after_attempt != current.attempt
                or current.status not in {"failed", "cancelled"}
            ):
                raise KernelError(
                    "invalid_request",
                    "Retry must name a failed or cancelled current attempt.",
                )
            if (
                cap is not None
                and sum(
                    entry.status not in TERMINAL
                    for (owner, _), entry in self._units.items()
                    if owner == app
                )
                >= cap
            ):
                raise KernelError("at_capacity", "The app's in-flight cap is full.")
            if current is None:
                current = self._units[key] = _Unit(unit, files, checkpoint, usage)
            else:
                current.enqueue(
                    {
                        **current.unit,
                        "budget": unit["budget"],
                        "worker_classes": unit["worker_classes"],
                    }
                )
            try:
                self._schedule()
            except RuntimeError:
                self._publish(current, self._failure(current, current.attempt), {})
            return current.state()

    def _schedule(self):
        if self._scheduler is None:
            scheduler = Thread(target=self._schedule_pending, daemon=True)
            scheduler.start()
            self._scheduler = scheduler
        self._wake.set()

    def _schedule_pending(self):
        while True:
            with self._lock:
                pending = [
                    entry
                    for entry in self._units.values()
                    if entry.status in {"queued", "held"}
                ]
                if self._closed or (not pending and not self._threads):
                    self._scheduler = None
                    return
                self._wake.clear()
                for entry in pending:
                    self._advance(entry)
                fixture_waiting = any(
                    entry.unit["app"] == self._fixture["app"] for entry in pending
                )
            self._wake.wait(0.02 if fixture_waiting else 1)

    def _lookup(self, app, unit_id):
        self._app(app)
        if not isinstance(unit_id, str) or not DIGEST.fullmatch(unit_id):
            raise KernelError("invalid_request", "Invalid unit ID.")
        try:
            return self._units[app, unit_id]
        except KeyError:
            raise KernelError(
                "unknown_unit", "No unit with that ID in this app."
            ) from None

    def _released(self, entry, name):
        return control_path(self._controls, entry.unit, entry.attempt, name).exists()

    def _advance(self, entry):
        fixture = entry.unit["app"] == self._fixture["app"]
        if entry.status == "held" and not entry.admission_hold:
            if fixture:
                ready = self._released(entry, "resume")
            else:
                ready = self._wall_clock() >= entry.resumed_at
            if not ready:
                return
            entry.enqueue(entry.unit)
            return  # Let observers see that the next attempt is queued.
        if entry.status != "queued" and not entry.admission_hold:
            return
        if fixture and entry.attempt == 1:
            pause = scenario_for(entry.files).get("pause")
            if pause in {"queued", "admission"} and not self._released(entry, "admit"):
                if pause == "admission":
                    entry.status, entry.admission_hold = "held", True
                return
        app = entry.unit["app"]
        if (
            not fixture
            and sum(owner == app for owner in self._threads.values())
            >= self._max_inflight
        ):
            return  # A cancelled attempt can still be unwinding.
        entry.status, entry.admission_hold = "running", False
        root = (
            self._root / entry.unit["app"] / entry.unit["unit_id"] / str(entry.attempt)
        )
        entry.running_out = root / "out"
        execution = Thread(
            target=self._run,
            args=(
                entry,
                root,
                entry.unit,
                entry.attempt,
                entry.checkpoint,
                entry.usage,
                entry.cancelled,
                fixture,
            ),
            daemon=True,
        )
        self._threads[execution] = app
        try:
            execution.start()
        except RuntimeError:
            self._threads.pop(execution)
            self._publish(entry, self._failure(entry, entry.attempt), {})

    def observe(self, app, unit_id):
        with self._lock:
            return self._lookup(app, unit_id).state()

    @staticmethod
    def _extends(entry, result):
        if any(
            key not in result["checkpoint"] or result["checkpoint"][key] != value
            for key, value in entry.checkpoint.items()
        ):
            raise ValueError("completed reply changed")
        by_digest = {row["call_digest"]: row for row in result["usage"]}
        if any(by_digest.get(row["call_digest"]) != row for row in entry.usage):
            raise ValueError("completed metering changed")

    @staticmethod
    def _failure(entry, attempt):
        return result_for(
            attempt,
            entry.checkpoint,
            entry.usage,
            status="failed",
            reason="runner_failure",
        )

    def _run(self, entry, root, unit, attempt, checkpoint, usage, cancelled, fixture):
        outputs = {}
        out = root / "out"
        result = None
        try:
            write_bundle(root / "bundle", unit, entry.files, checkpoint, usage)
            if fixture:
                exit_code = run_fixture(root / "bundle", out, attempt, self._controls)
            else:
                exit_code = run_bundle(
                    root / "bundle",
                    out,
                    attempt,
                    factory=lambda value: self._model(value, cancelled),
                    cancelled=cancelled,
                    **(
                        {"reply_by_digest": self._reply_by_digest}
                        if self._reply_by_digest is not None
                        else {}
                    ),
                )
            result = decode_json(read_file(out, "result.json"))
            validate("runner-result", result)
            if (
                result["attempt"] != attempt
                or EXIT_CODES[result["status"]] != exit_code
                or any(
                    decode_json(read_file(out, f"{name}.json")) != result[name]
                    for name in ("checkpoint", "usage")
                )
            ):
                raise ValueError("inconsistent runner result")
            outputs = {name: read_file(out, name) for name in result["outputs"]}
        except Exception:
            # A runner error must still settle the attempt. Exception messages
            # can contain harness diagnostics, so they are not published.
            result = None
        finally:
            with self._lock:
                self._threads.pop(current_thread())
                current_attempt = entry.status == "running" and entry.attempt == attempt
                if current_attempt:
                    if result is not None:
                        try:
                            self._extends(entry, result)
                        except ValueError:
                            result = None
                    if result is None:
                        self._recover_progress(entry, out)
                        result, outputs = self._failure(entry, attempt), {}
                try:
                    shutil.rmtree(root)
                except FileNotFoundError:
                    pass
                except OSError:
                    logging.getLogger(__name__).warning(
                        "Could not remove Local attempt directory"
                    )
                if current_attempt:
                    self._publish(entry, result, outputs)
                self._wake.set()
                if fixture:
                    marker = control_path(
                        self._controls, unit, attempt, "publication_checked"
                    )
                    marker.parent.mkdir(parents=True, exist_ok=True)
                    marker.touch()

    def _publish(self, entry, result, outputs):
        if (
            len(result["checkpoint"]) > len(entry.checkpoint)
            or result["status"] != "held"
        ):
            entry.hold_delay = 30
        entry.status = result["status"]
        entry.result = {**result, "kernel": self.metadata.copy()}
        entry.checkpoint, entry.usage = result["checkpoint"], result["usage"]
        entry.outputs = outputs
        entry.running_out = None
        if entry.status == "held":
            now = self._wall_clock()
            retry_at = result["retry_at"]
            reset = parse_timestamp(retry_at).timestamp() if retry_at else now
            entry.resumed_at = max(reset, now + entry.hold_delay)
            entry.hold_delay = min(entry.hold_delay * 2, 900)

    def collect(self, app, unit_id, out_dir):
        out = Path(out_dir)
        if not out.is_absolute():
            raise KernelError("invalid_request", "out_dir must be absolute.")
        with self._lock:
            entry = self._lookup(app, unit_id)
            if entry.result is None:
                raise KernelError(
                    "result_unavailable", "No completed Result is available."
                )
            result, outputs = copy.deepcopy(entry.result), entry.outputs
        try:
            # Check all destinations before materializing any outputs.
            destinations = {name: output_path(out, name) for name in outputs}
            for name, data in outputs.items():
                _write_atomic(destinations[name], data, private=True)
        except OSError:
            raise KernelError("result_unavailable", MATERIALIZATION_FAILED) from None
        except ValueError:
            raise KernelError(
                "invalid_request", "Invalid destination under out_dir."
            ) from None
        return result

    def _recover_progress(self, entry, out):
        try:
            progress = decode_json(read_file(out, PROGRESS))
            validate_checkpoint(progress["checkpoint"], progress["usage"])
            self._extends(entry, progress)
        except (OSError, ValueError, KeyError, TypeError):
            return
        entry.checkpoint, entry.usage = progress["checkpoint"], progress["usage"]

    def _cancel(self, entry):
        if entry.status in TERMINAL:
            return entry.state()
        entry.cancelled.set()
        if entry.running_out is not None:
            self._recover_progress(entry, entry.running_out)
        entry.admission_hold = False
        self._publish(
            entry,
            result_for(
                entry.attempt, entry.checkpoint, entry.usage, status="cancelled"
            ),
            {},
        )
        return entry.state()

    def cancel(self, app, unit_id):
        with self._lock:
            return self._cancel(self._lookup(app, unit_id))
