"""Deterministic runner for the synthetic conformance app."""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

from ..catalog import module_root
from .contract import bundle_snapshot, decode_json, read_file, read_json
from .runner import Reply, RunnerStop, execute_calls, result_for, write_result

FIXTURES = "tests/fixtures/work-unit/v1"


def absolute_control_dir(value):
    path = Path(value)
    if not path.is_absolute():
        raise argparse.ArgumentTypeError(
            "expected a nonempty absolute control directory"
        )
    return path


def registration():
    return read_json(module_root() / FIXTURES / "app.json")


def scenario_for(files):
    return decode_json(files["scenario.json"]) if "scenario.json" in files else {}


def control_path(root: Path, unit: dict, attempt: int, name: str) -> Path:
    return root / unit["unit_id"] / str(attempt) / name


def run_fixture(bundle: Path, out: Path, attempt: int, controls: Path) -> int:
    unit = decode_json(read_file(bundle, "unit.json"))
    checkpoint, usage, files = bundle_snapshot(
        unit, bundle, registration()["bundle_max_bytes"]
    )
    scenario = scenario_for(files)
    started = control_path(controls, unit, attempt, "started")
    started.parent.mkdir(parents=True, exist_ok=True)
    started.touch()
    try:
        if unit["code_ref"] != registration()["runner_code_ref"]:
            return write_result(
                out,
                result_for(
                    attempt,
                    checkpoint,
                    usage,
                    status="failed",
                    reason="code_ref_mismatch",
                ),
            )
        if scenario.get("pause") == "running" and attempt == 1:
            release = control_path(controls, unit, attempt, "finish")
            deadline = time.monotonic() + 45
            while not release.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            if not release.exists():
                return write_result(
                    out,
                    result_for(
                        attempt,
                        checkpoint,
                        usage,
                        status="failed",
                        reason="runner_failure",
                    ),
                )
        elapsed = 0

        def model(payload, _tokens, _seconds):
            nonlocal elapsed
            number = payload["fixture_call"]
            if number == 2 and attempt == 1:
                stop = scenario.get("first_attempt")
                if stop in {"provider_quota_exhausted", "sign_in_required"}:
                    if scenario.get("retry_at") is not None:
                        raise RunnerStop("held", stop, scenario["retry_at"])
                    raise RunnerStop("held", stop)
                if stop == "failed":
                    raise RunnerStop("failed", "fixture_failure")
                if stop == "cancelled":
                    raise RunnerStop("cancelled")
            if number == 1 and scenario.get("first_attempt") == "deadline":
                elapsed = 1
            return Reply(
                {"reply": f"fixture reply {number}"},
                10 * number,
                2 * number,
                number,
                2 * number,
                "local",
            )

        return execute_calls(
            unit,
            attempt,
            [{"fixture_call": 1}, {"fixture_call": 2}],
            out,
            checkpoint,
            usage,
            model,
            started=0,
            clock=lambda: elapsed,
        )
    finally:
        control_path(controls, unit, attempt, "returned").touch()


def fixture_main(bundle: Path, out: Path, controls: Path | None = None) -> int:
    control_dir = controls or os.environ.get("WORK_UNIT_FIXTURE_CONTROL_DIR")
    if not control_dir:
        print(
            "Pass --controls or set WORK_UNIT_FIXTURE_CONTROL_DIR to the shared control directory.",
            file=sys.stderr,
        )
        return 1
    try:
        control_dir = absolute_control_dir(control_dir)
    except argparse.ArgumentTypeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return run_fixture(
        bundle.absolute(),
        out.absolute(),
        int(os.environ["WORK_UNIT_ATTEMPT"]),
        control_dir,
    )
