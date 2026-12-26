import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from functools import partial
from http.client import IncompleteRead
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

from sew.cli import main
from sew.harnesses import claude_code, codex
from sew.insight.grade import _ask, grade_run
from sew.insight.run import write_json
from sew.kernel import (
    CommandKernel,
    HostKernel,
    KernelError,
    LocalKernel,
    PlannedUnit,
    run_units,
    unit_id,
)
from sew.kernel.contract import (
    MATERIALIZATION_FAILED,
    decode_json,
    read_json,
    validate,
    validator,
    write_bundle,
)
from sew.kernel.fixture import control_path, run_fixture
from sew.kernel import model as kernel_model
from sew.kernel.runner import Reply, call_digest, code_ref

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "work-unit" / "v1"
VECTORS = read_json(FIXTURES / "vectors.json")


def fixture_unit(tmp, *, scenario=None, changes=None):
    unit = {**VECTORS[0]["unit"], **(changes or {})}
    files = {"scenario.json": json.dumps(scenario).encode()} if scenario else {}
    unit["bundle"] = {
        "files": [
            {"path": path, "sha256": hashlib.sha256(data).hexdigest()}
            for path, data in files.items()
        ]
    }
    unit["unit_id"] = unit_id(unit)
    write_bundle(tmp, unit, files)
    return unit


def awaited(kernel, unit, status, attempt=1):
    deadline = time.monotonic() + 3
    while True:
        state = kernel.observe(unit["app"], unit["unit_id"])
        if state["status"] == status and state["attempt"] == attempt:
            return state
        assert time.monotonic() < deadline, state
        time.sleep(0.005)


@pytest.mark.parametrize("vector", VECTORS, ids=lambda v: v["name"])
def test_schema_round_trip(vector):
    for name in ("unit", "runner-result", "state", "result"):
        Draft202012Validator.check_schema(validator(name).schema)
    for definition in vector.get("units", {"fixture": vector}).values():
        unit = definition["unit"]
        validate("unit", decode_json(json.dumps(unit).encode()))
        assert unit_id(unit) == unit["unit_id"]
    for step in vector.get("steps", ()):
        expected = step.get("expect", {})
        if step["op"] == "collect" and "status" in expected:
            validate("runner-result", decode_json(json.dumps(expected).encode()))
            validate(
                "result", {**expected, "kernel": {"name": "example", "version": "1"}}
            )
        if step["op"] in {"submit", "observe", "cancel"} and "status" in expected:
            validate(
                "state",
                {
                    **expected,
                    "unit_id": vector["units"][step["unit"]]["unit"]["unit_id"],
                },
            )


@pytest.mark.parametrize("path", ["line\n", "a\rb", "a\\b", ".", "a/..", "a//b"])
def test_wire_paths_reject_invalid_segments(path):
    unit = {
        **VECTORS[0]["unit"],
        "bundle": {"files": [{"path": path, "sha256": "a" * 64}]},
    }
    runner = {
        "attempt": 1,
        "status": "succeeded",
        "outputs": [path],
        "checkpoint": {},
        "usage": [],
    }
    result = {**runner, "kernel": {"name": "test", "version": "1"}}
    for name, value in (("unit", unit), ("runner-result", runner), ("result", result)):
        assert not validator(name).is_valid(value)


def test_local_conformance_command(monkeypatch, capsys):
    monkeypatch.delenv("WORK_UNIT_FIXTURE_CONTROL_DIR", raising=False)
    assert main(["insight", "unit", "conformance"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "Conformance wait budget: 20 s",
        *(f"PASS {vector['name']}" for vector in VECTORS),
    ]


def test_conformance_fixture_controls(tmp_path, monkeypatch):
    from sew.kernel import conformance

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("WORK_UNIT_FIXTURE_CONTROL_DIR", str(tmp_path / "fallback"))

    def check(kernel, controls, *, wait_seconds):
        assert isinstance(kernel, CommandKernel)
        assert controls == (tmp_path / "controls").resolve()
        assert wait_seconds is None
        return 0

    monkeypatch.setattr(conformance, "conformance", check)
    assert (
        main(
            [
                "insight",
                "unit",
                "conformance",
                "--kernel",
                "command",
                "--kernel-command",
                "kernel-cli unit",
                "--fixture-controls",
                str(tmp_path / "controls"),
            ]
        )
        == 0
    )


@pytest.mark.parametrize("value", ["", "relative"])
def test_invalid_explicit_control_paths(tmp_path, monkeypatch, capsys, value):
    monkeypatch.setenv("WORK_UNIT_FIXTURE_CONTROL_DIR", str(tmp_path / "fallback"))
    with pytest.raises(SystemExit) as exc:
        main(["insight", "unit", "conformance", "--fixture-controls", value])
    assert exc.value.code == 2
    assert "nonempty absolute control directory" in capsys.readouterr().err
    process = fixture_process(
        [
            "--bundle",
            str(tmp_path / "bundle"),
            "--out",
            str(tmp_path / "out"),
            "--controls",
            value,
        ],
        WORK_UNIT_FIXTURE_CONTROL_DIR=str(tmp_path / "fallback"),
    )
    assert process.returncode == 2
    assert "nonempty absolute control directory" in process.stderr


def test_host_conformance_requires_fixture_controls(monkeypatch, capsys):
    monkeypatch.delenv("WORK_UNIT_FIXTURE_CONTROL_DIR", raising=False)
    assert main(["insight", "unit", "conformance", "--kernel", "host"]) != 0
    assert capsys.readouterr().err.splitlines() == [
        "Pass --fixture-controls or set WORK_UNIT_FIXTURE_CONTROL_DIR "
        "to the fixture's shared control directory."
    ]


@pytest.mark.parametrize("seconds", ["0", "901", "2.5", "abc"])
def test_conformance_rejects_invalid_wait_seconds(seconds, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["insight", "unit", "conformance", "--wait-seconds", seconds])
    assert exc.value.code == 2
    assert (
        capsys.readouterr()
        .err.splitlines()[-1]
        .endswith("argument --wait-seconds: must be an integer from 1 to 900")
    )


def test_failing_vector_releases_inflight_unit(tmp_path):
    from sew.kernel.conformance import VectorFailure, _lifecycle, _Wait

    unit = VECTORS[0]["unit"]
    vector = {
        "app": unit["app"],
        "units": {"fixture": {"unit": unit, "files": {}}},
        "steps": [
            {"op": "submit", "unit": "fixture", "expect": {"attempt": 99}},
        ],
    }
    cancelled = []

    def cancel(app, uid):
        cancelled.append((app, uid))
        return {"unit_id": uid, "status": "cancelled", "attempt": 1}

    kernel = SimpleNamespace(
        submit=lambda unit, bundle: {
            "unit_id": unit["unit_id"],
            "status": "running",
            "attempt": 1,
        },
        cancel=cancel,
        observe=lambda app, uid: {"unit_id": uid, "status": "cancelled", "attempt": 1},
    )
    controls = tmp_path / "controls"
    clock = FakeClock()
    with pytest.raises(VectorFailure, match="unexpected state"):
        _lifecycle(
            kernel,
            vector,
            tmp_path,
            controls,
            "test",
            _Wait(20, 1, clock.clock, clock.sleep),
        )
    [(app, uid)] = cancelled
    assert app == unit["app"]
    assert (controls / uid / "1" / "finish").exists()


def fixture_process(args, **extra_env):
    return subprocess.run(
        [sys.executable, str(FIXTURES / "fixture-run.py"), *args],
        env={
            "PATH": os.defpath,
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "lib" / "python"),
            "WORK_UNIT_ATTEMPT": "2",
            **extra_env,
        },
        capture_output=True,
        text=True,
        timeout=15,
    )


@pytest.mark.parametrize(
    ("position", "with_environment"),
    [(0, False), (4, True), (None, True)],
    ids=["cleared-environment", "argument-precedence", "environment-fallback"],
)
def test_fixture_runner_controls(tmp_path, position, with_environment):
    bundle = tmp_path / "bundle"
    out = tmp_path / "out"
    controls = tmp_path / "controls"
    fallback = tmp_path / "fallback"
    unit = fixture_unit(bundle)
    args = ["--bundle", str(bundle), "--out", str(out)]
    environment = {}
    if with_environment:
        environment["WORK_UNIT_FIXTURE_CONTROL_DIR"] = str(fallback)
    if position is not None:
        args[position:position] = ["--controls", str(controls)]

    process = fixture_process(args, **environment)
    assert process.returncode == 0, process.stderr
    if position is not None:
        assert not fallback.exists()
    root = fallback if position is None else controls
    attempt_dir = root / unit["unit_id"] / "2"
    assert (attempt_dir / "started").is_file()
    assert (attempt_dir / "returned").is_file()
    result = read_json(out / "result.json")
    assert result["status"] == "succeeded"
    assert result["attempt"] == 2
    assert result["checkpoint"] == read_json(out / "checkpoint.json")
    assert result["usage"] == read_json(out / "usage.json")


def test_fixture_runner_requires_controls(tmp_path):
    bundle = tmp_path / "bundle"
    out = tmp_path / "out"
    fixture_unit(bundle)
    process = fixture_process(["--bundle", str(bundle), "--out", str(out)])
    assert process.returncode != 0
    assert process.stderr.splitlines() == [
        "Pass --controls or set WORK_UNIT_FIXTURE_CONTROL_DIR to the shared control directory."
    ]


def test_fixture_result_and_local_publication(tmp_path):
    unit = fixture_unit(
        tmp_path / "bundle", scenario={"first_attempt": "provider_quota_exhausted"}
    )
    raw_out = tmp_path / "raw"
    assert run_fixture(tmp_path / "bundle", raw_out, 1, tmp_path / "controls") == 2
    runner = read_json(raw_out / "result.json")
    validate("runner-result", runner)
    assert not {"kernel", "cost"} & runner.keys()
    assert runner["checkpoint"] == read_json(raw_out / "checkpoint.json")
    assert runner["usage"] == read_json(raw_out / "usage.json")
    with LocalKernel(fixture_controls=tmp_path / "local-controls") as kernel:
        kernel.submit(unit, tmp_path / "bundle")
        awaited(kernel, unit, "held")
        result = kernel.collect(unit["app"], unit["unit_id"], tmp_path / "out")
    validate("result", result)
    assert result == {**runner, "kernel": {"name": "Local", "version": "1"}}
    with pytest.raises(ValueError):
        validate("runner-result", result)


def test_local_collect_can_retry_a_materialization_failure(tmp_path, monkeypatch):
    from sew.kernel import local

    bundle = tmp_path / "bundle"
    unit = fixture_unit(bundle)
    app, uid = unit["app"], unit["unit_id"]
    out = tmp_path / "out"

    def no_space(*_, **__):
        raise OSError("Scratch full")

    with LocalKernel() as kernel:
        kernel.submit(unit, bundle)
        awaited(kernel, unit, "succeeded")
        with monkeypatch.context() as patch:
            patch.setattr(local, "_write_atomic", no_space)
            with pytest.raises(KernelError, match="Unable to materialize") as caught:
                kernel.collect(app, uid, out)
            assert caught.value.code == "result_unavailable"
        result = kernel.collect(app, uid, out)
        assert result["status"] == "succeeded"
        assert result["outputs"]
        assert all((out / name).is_file() for name in result["outputs"])


@contextmanager
def command_fixture(tmp_path, kernel):
    requests = []
    errors = []
    mailbox = tmp_path / "mailbox"
    mailbox.mkdir()
    stop = Event()

    def serve():
        while not stop.wait(0.005):
            for path in sorted(mailbox.glob("*.request")):
                try:
                    op, request = read_json(path)
                    requests.append((op, request))
                    result = getattr(kernel, op)(**request)
                    response = [0, result]
                except KernelError as exc:
                    error = {"code": exc.code, "message": str(exc)}
                    if exc.code == "at_capacity":
                        error["retry_after_seconds"] = exc.retry_after_seconds
                    response = [1, {"error": error}]
                except Exception as exc:
                    errors.append(exc)
                    response = [
                        1,
                        {
                            "error": {
                                "code": "internal_error",
                                "message": "Fixture server failed.",
                            }
                        },
                    ]
                path.unlink()
                write_json(path.with_suffix(".response"), response)

    thread = Thread(target=serve, daemon=True)
    thread.start()
    prefix = [
        sys.executable,
        "-S",
        str(FIXTURES / "command-kernel.py"),
        str(mailbox),
    ]
    try:
        yield prefix, requests
    finally:
        stop.set()
        thread.join(timeout=5)
        assert not thread.is_alive()
        if errors:
            raise AssertionError("Fixture server failed") from errors[0]


@pytest.fixture
def stateful_command(tmp_path, monkeypatch):
    controls = tmp_path / "controls"
    monkeypatch.setenv("WORK_UNIT_FIXTURE_CONTROL_DIR", str(controls))
    with LocalKernel(fixture_controls=controls) as kernel:
        with command_fixture(tmp_path, kernel) as fixture:
            yield fixture


def test_command_envelopes(tmp_path, stateful_command):
    prefix, requests = stateful_command
    kernel = CommandKernel(prefix)
    unit = fixture_unit(tmp_path / "bundle", changes={"code_ref": "fixture-mismatch"})
    app, uid = unit["app"], unit["unit_id"]
    with pytest.raises(KernelError, match="bundle_dir must be absolute"):
        kernel.submit(unit, Path("relative"))
    with pytest.raises(KernelError, match="out_dir must be absolute"):
        kernel.collect(app, uid, Path("relative"))
    assert requests == []
    assert kernel.describe()["limits"] == {"max_inflight": None}
    assert kernel.describe(app)["limits"] == {"max_inflight": 1}
    with pytest.raises(KernelError, match="unknown_unit") as unknown:
        kernel.observe(app, uid)
    assert unknown.value.code == "unknown_unit"
    kernel.submit(unit, tmp_path / "bundle")
    assert awaited(kernel, unit, "failed")["reason"] == "code_ref_mismatch"
    assert kernel.collect(app, uid, tmp_path / "out")["status"] == "failed"
    assert kernel.cancel(app, uid)["status"] == "failed"
    kernel.submit(unit, tmp_path / "bundle", 1)
    assert requests[0:4] == [
        ("describe", {}),
        ("describe", {"app": app}),
        ("observe", {"app": app, "unit_id": uid}),
        ("submit", {"unit": unit, "bundle_dir": str(tmp_path / "bundle")}),
    ]
    assert requests[-3:] == [
        ("collect", {"app": app, "unit_id": uid, "out_dir": str(tmp_path / "out")}),
        ("cancel", {"app": app, "unit_id": uid}),
        (
            "submit",
            {
                "unit": unit,
                "bundle_dir": str(tmp_path / "bundle"),
                "retry_after_attempt": 1,
            },
        ),
    ]
    with pytest.raises(KernelError, match="Invalid command kernel response") as invalid:
        CommandKernel([sys.executable, "-c", "print('{} {}')"]).describe()
    assert invalid.value.code == "internal_error"


def test_command_conformance_twice(stateful_command, capsys):
    import shlex

    prefix, requests = stateful_command
    args = [
        "insight",
        "unit",
        "conformance",
        "--kernel",
        "command",
        "--kernel-command",
        shlex.join(prefix),
    ]
    first_ids = set()
    for _ in range(2):
        offset = len(requests)
        rc = main(args)
        lines = capsys.readouterr().out.splitlines()
        assert rc == 0, lines
        assert lines == [
            "Conformance wait budget: 180 s",
            *(f"PASS {vector['name']}" for vector in VECTORS),
        ]
        ids = {
            request["unit"]["unit_id"]
            for op, request in requests[offset:]
            if op == "submit"
        }
        assert ids
        assert not first_ids & ids
        first_ids = ids


def test_host_kernel_delegates_and_refuses(tmp_path):
    unit = fixture_unit(tmp_path / "bundle", scenario={"pause": "queued"})
    app, uid = unit["app"], unit["unit_id"]
    with LocalKernel() as local:
        host = HostKernel(SimpleNamespace(kernel=lambda: local))
        assert host.describe(app)["limits"]["max_inflight"] == 1
        assert host.submit(unit, tmp_path / "bundle")["status"] == "queued"
        assert host.observe(app, uid)["status"] == "queued"
        assert host.cancel(app, uid)["status"] == "cancelled"
        assert host.collect(app, uid, tmp_path / "out")["status"] == "cancelled"
    with pytest.raises(KernelError, match="resolved host does not provide"):
        HostKernel(SimpleNamespace())


def test_local_insight_bytes_and_checkpoint_skip(
    tmp_path, insight_helpers, monkeypatch
):
    monkeypatch.setenv("WORK_UNIT_RUNNER_CODE_REF", "a" * 40)
    fixture = tmp_path / "ins"
    plan, _ = insight_helpers.run(fixture)
    fixture_calls = []

    def create_model():
        return insight_helpers.model(fixture_calls)

    summary = grade_run(
        Path(plan["run_dir"]),
        extractor=create_model,
        judge=create_model,
        capture=insight_helpers.pages.__getitem__,
        workers=1,
        set_root=fixture,
        progress=None,
    )
    assert not summary["errors"]
    assert len(fixture_calls) >= 2
    payloads = fixture_calls[:2]
    direct = insight_helpers.model([])
    expected = [_ask(direct, payload, lambda value: value) for payload in payloads]
    direct_path = tmp_path / "direct.json"
    write_json(direct_path, expected)

    unit = {
        **VECTORS[0]["unit"],
        "app": "searchlight",
        "command": "insight-unit",
        "code_ref": code_ref(),
        "worker_classes": ["test-worker"],
        "model": direct.model_id,
        "budget": {"max_calls": 1, "max_tokens": 12, "deadline_seconds": 20},
    }
    data = json.dumps(payloads).encode()
    unit["bundle"] = {
        "files": [{"path": "calls.json", "sha256": hashlib.sha256(data).hexdigest()}]
    }
    unit["unit_id"] = unit_id(unit)
    bundle = tmp_path / "bundle"
    write_bundle(bundle, unit, {"calls.json": data})
    seen = []
    model = insight_helpers.model(seen)

    def factory(_unit, _cancelled):
        return lambda payload, _tokens, _seconds: Reply(
            model(payload), 10, 2, 1, 2, "local"
        )

    with LocalKernel(
        model_factory=factory, worker_models={"test-worker": [direct.model_id]}
    ) as kernel:
        kernel.submit(unit, bundle)
        state = awaited(kernel, unit, "failed")
        assert state["reason"] == "max_calls_exhausted"
        first = kernel.collect(unit["app"], unit["unit_id"], tmp_path / "out")
        assert list(first["checkpoint"]) == [call_digest(0, payloads[0])]
        assert seen == payloads[:1]
        # The cap applies anew and the saved reply is never sent to the transport.
        kernel.submit(unit, bundle, retry_after_attempt=1)
        awaited(kernel, unit, "succeeded", attempt=2)
        result = kernel.collect(unit["app"], unit["unit_id"], tmp_path / "out")
    assert seen == payloads
    assert result["usage"][:1] == first["usage"]
    assert sum(row["tokens_in"] + row["tokens_out"] for row in result["usage"]) == 24
    assert (tmp_path / "out/replies.json").read_bytes() == direct_path.read_bytes()


@pytest.mark.parametrize("available", [False, True])
def test_runner_cli_refuses_mismatch_before_access(tmp_path, monkeypatch, available):
    monkeypatch.setenv("WORK_UNIT_RUNNER_CODE_REF", "fixture-ref")
    if not available:
        monkeypatch.setattr("sew.kernel.runner.code_ref", lambda: None)
    unit = fixture_unit(tmp_path / "bundle", changes={"code_ref": "different-ref"})
    monkeypatch.setenv("WORK_UNIT_ATTEMPT", "7")
    out = tmp_path / "out"
    assert (
        main(
            [
                "insight",
                "unit",
                "run",
                "--bundle",
                str(tmp_path / "bundle"),
                "--out",
                str(out),
            ]
        )
        == 1
    )
    result = read_json(out / "result.json")
    assert result["attempt"] == 7
    assert result["status"] == "failed"
    assert result["reason"] == (
        "code_ref_mismatch" if available else "code_ref_unavailable"
    )
    assert not result["checkpoint"]
    assert unit["code_ref"] != code_ref()


@pytest.mark.parametrize(
    "defect",
    ["oversize", "symlink", "digest", "duplicate", "traversal", "manifest", "pair"],
)
def test_invalid_bundle_refused_before_admission(tmp_path, defect):
    bundle = tmp_path / "bundle"
    unit = fixture_unit(bundle, scenario={"pause": "queued"})
    file = bundle / "files/scenario.json"
    if defect == "oversize":
        contents = json.dumps({"padding": "x" * 16385}).encode()
        file.write_bytes(contents)
        unit["bundle"]["files"][0]["sha256"] = hashlib.sha256(contents).hexdigest()
    if defect == "symlink":
        outside = tmp_path / "outside.json"
        outside.write_bytes(file.read_bytes())
        file.unlink()
        file.symlink_to(outside)
    if defect == "digest":
        file.write_text("{}")
    if defect == "duplicate":
        unit["bundle"]["files"].append({"path": "scenario.json", "sha256": "0" * 64})
    if defect == "traversal":
        unit["bundle"]["files"][0]["path"] = "../scenario.json"
    if defect == "manifest":
        unit["budget"] = {**unit["budget"], "max_calls": 5}
    if defect == "pair":
        write_json(bundle / "checkpoint.json", {})
    unit["unit_id"] = unit_id(unit)
    if defect != "manifest":
        write_json(bundle / "unit.json", unit)
    with LocalKernel() as kernel:
        with pytest.raises(KernelError) as refused:
            kernel.submit(unit, bundle)
        assert refused.value.code == "invalid_request"
        with pytest.raises(KernelError) as unknown:
            kernel.observe(unit["app"], unit["unit_id"])
        assert unknown.value.code == "unknown_unit"


class FakeClock:
    def __init__(self):
        self.time = 0
        self.sleeps = []

    def clock(self):
        return self.time

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.time += seconds


@pytest.mark.parametrize("matched", [True, False])
def test_conformance_wait_uses_the_result_of_a_read_in_progress(matched):
    from sew.kernel.conformance import VectorFailure, _Wait

    clock = FakeClock()
    wait = _Wait(1, 1, clock.clock, clock.sleep)
    read_times = []

    def read():
        read_times.append(clock.clock())
        clock.time += 2
        return matched

    if matched:
        assert wait.until(read, bool, "timed out")
    else:
        with pytest.raises(VectorFailure, match="timed out"):
            wait.until(read, bool, "timed out")
    assert read_times == [0]
    assert clock.sleeps == []


class TimedConformanceKernel:
    def __init__(self, clock, *, finish_after, cancel_after=0):
        self.clock = clock
        self.finish_after = finish_after
        self.cancel_after = cancel_after
        self.ready = {}
        self.submits = []

    def submit(self, unit, bundle_dir):
        now = self.clock.clock()
        self.submits.append((now, unit))
        if any(now < ready_at for ready_at, _ in self.ready.values()):
            raise KernelError("at_capacity", "another unit has not settled")
        uid = unit["unit_id"]
        self.ready[uid] = now + self.finish_after, "succeeded"
        return self.observe(unit["app"], uid)

    def cancel(self, app, unit_id):
        self.ready[unit_id] = self.clock.clock() + self.cancel_after, "cancelled"
        return self.observe(app, unit_id)

    def observe(self, app, unit_id):
        ready_at, outcome = self.ready[unit_id]
        return {
            "unit_id": unit_id,
            "status": outcome if self.clock.clock() >= ready_at else "running",
            "attempt": 1,
        }


def conformance_vector(name, *steps, attempt=1):
    unit = VECTORS[0]["unit"]
    return {
        "kind": "lifecycle",
        "name": name,
        "app": unit["app"],
        "units": {"fixture": {"unit": {**unit, "job": name}, "files": {}}},
        "steps": [
            {"op": "submit", "unit": "fixture", "expect": {"attempt": attempt}},
            *(dict(step, unit="fixture") for step in steps),
        ],
    }


def timed_conformance_cli(monkeypatch, controls, kernel, vectors, *, sleep=None):
    import sew.kernel
    from sew.kernel import conformance

    host = HostKernel(SimpleNamespace(kernel=lambda: kernel))
    monkeypatch.setattr(sew.kernel, "HostKernel", lambda: host)
    monkeypatch.setattr(conformance, "read_json", lambda path: vectors)
    monkeypatch.setattr(
        conformance,
        "conformance",
        partial(
            conformance.conformance,
            clock=kernel.clock.clock,
            sleep=sleep or kernel.clock.sleep,
        ),
    )
    return [
        "insight",
        "unit",
        "conformance",
        "--kernel",
        "host",
        "--fixture-controls",
        str(controls),
    ]


@pytest.mark.parametrize("seconds", [None, 20])
@pytest.mark.parametrize("op", ["observe", "wait_signal"])
def test_slow_host_conformance(tmp_path, monkeypatch, capsys, seconds, op):
    clock = FakeClock()
    kernel = TimedConformanceKernel(clock, finish_after=25 if op == "observe" else 0)

    def sleep(delay):
        clock.sleep(delay)
        if op == "wait_signal" and clock.clock() >= 25:
            marker = control_path(tmp_path, kernel.submits[0][1], 1, "returned")
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()

    step = (
        {"op": "observe", "expect": {"status": "succeeded"}, "wait": True}
        if op == "observe"
        else {"op": "wait_signal", "attempt": 1, "signal": "returned"}
    )
    args = timed_conformance_cli(
        monkeypatch, tmp_path, kernel, [conformance_vector("slow", step)], sleep=sleep
    )
    if seconds is not None:
        args += ["--wait-seconds", str(seconds)]
    assert main(args) == int(seconds is not None)
    header, result = capsys.readouterr().out.splitlines()
    assert header == f"Conformance wait budget: {seconds or 180} s"
    if seconds is None:
        assert result == "PASS slow"
        assert clock.clock() == pytest.approx(25, abs=0.02)
    else:
        assert result.startswith("FAIL slow (timed out waiting for")
        assert clock.clock() == seconds
    if op == "observe":
        assert set(clock.sleeps) == {1}


@pytest.mark.parametrize("passes", [True, False])
@pytest.mark.parametrize("seconds", [20, 30])
def test_host_settles_before_next_vector(
    tmp_path, monkeypatch, capsys, passes, seconds
):
    clock = FakeClock()
    kernel = TimedConformanceKernel(clock, finish_after=60, cancel_after=25)
    cancel = {"op": "cancel", "expect": {"status": "running"}}
    first = (
        conformance_vector("first", cancel)
        if passes
        else conformance_vector("first", attempt=99)
    )
    second = conformance_vector("second", cancel)
    args = timed_conformance_cli(monkeypatch, tmp_path, kernel, [first, second])
    assert main([*args, "--wait-seconds", str(seconds)]) == int(
        not passes or seconds < 25
    )
    _, first_line, second_line = capsys.readouterr().out.splitlines()
    assert [at for at, _ in kernel.submits] == [0, min(seconds, 25)]
    if seconds < 25:
        assert first_line.startswith("FAIL first")
        assert "timed out waiting for submitted units to settle" in first_line
        assert second_line == "FAIL second (step 1 submit returned at_capacity)"
    else:
        assert first_line.startswith("PASS first" if passes else "FAIL first")
        assert second_line == "PASS second"


@pytest.mark.parametrize(
    ("cleanup", "cancel_status"),
    [
        (False, None),
        (False, "running"),
        (False, "cancelled"),
        (True, "running"),
        (True, "cancelled"),
    ],
)
def test_host_settlement_accepts_only_a_cancelled_hold(
    tmp_path, monkeypatch, capsys, cleanup, cancel_status
):
    clock = FakeClock()
    kernel = TimedConformanceKernel(clock, finish_after=60)
    kernel.submit = lambda unit, bundle_dir: {
        "unit_id": unit["unit_id"],
        "attempt": 1,
        "status": "running",
    }
    kernel.observe = lambda app, unit_id: {
        "unit_id": unit_id,
        "attempt": 1,
        "status": "held",
        "reason": "window_pacing",
        "retry_at": None,
    }
    kernel.cancel = lambda app, unit_id: {
        "unit_id": unit_id,
        "attempt": 1,
        "status": cancel_status,
    }
    if cleanup:
        vector = conformance_vector("hold", attempt=99)
    else:
        steps = [{"op": "observe", "expect": {"status": "held"}}]
        if cancel_status is not None:
            steps.append({"op": "cancel", "expect": {"status": cancel_status}})
        vector = conformance_vector("hold", *steps)
    args = timed_conformance_cli(monkeypatch, tmp_path, kernel, [vector])
    cancelled = cancel_status == "cancelled"
    assert main([*args, "--wait-seconds", "1"]) == int(cleanup or not cancelled)
    _, result = capsys.readouterr().out.splitlines()
    if cleanup:
        assert "step 1 submit returned unexpected state or Result fields" in result
    elif cancelled:
        assert result == "PASS hold"
    assert ("timed out waiting for submitted units to settle" in result) == (
        not cancelled
    )


@pytest.mark.parametrize("host_unavailable", [True, False])
def test_host_settlement_failure_preserves_original_reason(
    tmp_path, monkeypatch, capsys, host_unavailable
):
    from sew.host import HostUnavailable

    clock = FakeClock()
    kernel = TimedConformanceKernel(clock, finish_after=60, cancel_after=60)
    error_type = HostUnavailable if host_unavailable else ValueError

    def collect(app, unit_id, out_dir):
        raise error_type("collection service interrupted")

    kernel.collect = collect
    vectors = [
        conformance_vector("first", {"op": "collect"}),
        conformance_vector("next"),
    ]
    args = timed_conformance_cli(monkeypatch, tmp_path, kernel, vectors)
    assert main([*args, "--wait-seconds", "1"]) == 1
    output = capsys.readouterr()
    if host_unavailable:
        assert output.err.splitlines() == [
            "collection service interrupted",
            "timed out waiting for submitted units to settle",
        ]
        assert len(kernel.submits) == 1
    else:
        assert (
            "FAIL first (invalid response or fixture files. "
            "timed out waiting for submitted units to settle)" in output.out
        )
        assert len(kernel.submits) == 2


class SubmissionKernel:
    def __init__(self, clock, *, cap, refuses, delay):
        self.clock, self.cap, self.refuses, self.delay = clock, cap, refuses, delay
        self.active = set()
        self.peak = 0
        self.submissions = []

    def describe(self, app):
        return {
            "contract": "work-unit/v1",
            "kernel": {"name": "fake", "version": "1"},
            "limits": {"max_inflight": self.cap},
        }

    def submit(self, unit, bundle_dir):
        uid = unit["unit_id"]
        self.submissions.append((uid, self.clock.clock()))
        if self.refuses.get(uid, 0):
            self.refuses[uid] -= 1
            raise KernelError(
                "at_capacity",
                "another job holds capacity",
                retry_after_seconds=self.delay,
            )
        self.active.add(uid)
        self.peak = max(self.peak, len(self.active))
        return {"status": "queued", "attempt": 1}

    def observe(self, app, unit_id):
        assert unit_id in self.active
        self.active.remove(unit_id)
        return {"status": "succeeded", "attempt": 1}

    def collect(self, app, unit_id, out_dir):
        return {"status": "succeeded", "attempt": 1}


@pytest.mark.parametrize(
    "cap, refusals, delay, times, peak",
    [
        (1, {"a": 1}, 4, [("a", 0), ("a", 4), ("b", 4)], 1),
        (1, {"a": 2}, 0, [("a", 0), ("a", 30), ("a", 90), ("b", 90)], 1),
        (
            1,
            {"a": 6},
            None,
            [("a", s) for s in (0, 30, 90, 210, 450, 750, 1050)] + [("b", 1050)],
            1,
        ),
        (2, {"b": 1}, 150, [("a", 0), ("b", 0), ("b", 0)], 1),
        (2, {}, None, [("a", 0), ("b", 0)], 2),
    ],
)
def test_submission_window(tmp_path, cap, refusals, delay, times, peak):
    clock = FakeClock()
    kernel = SubmissionKernel(clock, cap=cap, refuses=refusals, delay=delay)
    plan = [
        PlannedUnit({"app": "fixture", "unit_id": uid}, tmp_path, tmp_path / uid)
        for uid in "ab"
    ]
    results = list(
        run_units(kernel, "fixture", plan, clock=clock.clock, sleep=clock.sleep)
    )
    assert [item for item, _ in results] == plan
    assert kernel.submissions == times
    assert kernel.peak == peak
    assert max(clock.sleeps, default=0) <= 300


@pytest.mark.parametrize(
    "errors, retry_after, visible_attempt, submit_times",
    [
        (["internal_error", "invalid_request"], 1, 1, [0, 1]),
        (["internal_error", "invalid_request"], 1, 2, [0, 1]),
        (["internal_error", "at_capacity", "invalid_request"], None, 1, [0, 1, 5]),
        (["internal_error"] * 4, None, 1, [0, 1, 3, 7]),
    ],
    ids=["stale-attempt", "new-attempt", "capacity-before-refusal", "exhausted-errors"],
)
def test_submission_recovers_uncertain_admission(
    tmp_path, errors, retry_after, visible_attempt, submit_times
):
    clock = FakeClock()
    submissions, observations, collections, prepared = [], [], [], []
    item = PlannedUnit(
        {"app": "fixture", "unit_id": "a"},
        tmp_path,
        tmp_path / "out",
        retry_after_attempt=retry_after,
    )
    failures = iter(errors)
    state = {"status": "succeeded", "attempt": visible_attempt}

    class RecoveryKernel(SubmissionKernel):
        def submit(self, unit, bundle_dir, retry_after_attempt=None):
            assert (unit, bundle_dir) == (item.unit, item.bundle_dir)
            assert retry_after_attempt == retry_after
            submissions.append(clock.time)
            code = next(failures)
            raise KernelError(code, "Submission failed", retry_after_seconds=4)

        def observe(self, app, unit_id):
            observations.append((app, unit_id))
            return state

        def collect(self, app, unit_id, out_dir):
            collections.append((app, unit_id, out_dir))
            return state

    kernel = RecoveryKernel(clock, cap=1, refuses={}, delay=None)
    results = run_units(
        kernel,
        "fixture",
        [item],
        clock=clock.clock,
        sleep=clock.sleep,
        before_submit=prepared.append,
    )
    if visible_attempt == retry_after:
        with pytest.raises(KernelError, match="Only an earlier attempt") as caught:
            list(results)
        assert caught.value.code == "submission_unconfirmed"
        assert not collections
    else:
        assert list(results) == [(item, state)]
        assert collections == [("fixture", "a", item.out_dir)]
    assert observations == [("fixture", "a")]
    assert submissions == submit_times
    assert prepared == [item] * len(errors)


@pytest.mark.parametrize("harness", [claude_code.SPEC.id, codex.SPEC.id])
def test_environment_model_uses_registered_harness(tmp_path, monkeypatch, harness):
    for name in (
        "WORK_UNIT_MODEL_BASE_URL",
        "WORK_UNIT_MODEL_TOKEN",
        "OPENAI_API_KEY",
        "WORK_UNIT_CODEX_AUTH_JSON",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("WORK_UNIT_HARNESS", harness)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "fixture")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    (tmp_path / "auth.json").write_text('{"tokens":{"access_token":"fixture-login"}}')
    unit = VECTORS[0]["unit"]
    cancelled = Event()
    calls = []

    def judge_model(unit, harness, cancelled, **options):
        calls.append((unit, harness, cancelled, options))

    monkeypatch.setattr(kernel_model, "judge_model", judge_model)
    kernel_model.environment_model(unit, cancelled)

    [(passed_unit, passed_harness, passed_event, options)] = calls
    assert (passed_unit, passed_harness, passed_event) == (unit, harness, cancelled)
    assert options["harness_auth"] == "account"
    if harness == claude_code.SPEC.id:
        assert options["environment"]["ANTHROPIC_AUTH_TOKEN"] == "fixture"
        assert "CODEX_HOME" not in options["environment"]
    else:
        assert options["codex_unit_auth"].home == str(tmp_path)
        assert "ANTHROPIC_AUTH_TOKEN" not in options["environment"]


@pytest.mark.parametrize(
    "interruption",
    [
        "quota",
        "http",
        "usage",
        "model",
        "length",
        "cancel-complete",
        signal.SIGTERM,
        signal.SIGINT,
    ],
)
def test_runner_cli_route_resume(tmp_path, monkeypatch, interruption):
    import io
    from urllib.error import HTTPError

    from sew.kernel import model as runner_model

    monkeypatch.setenv("WORK_UNIT_RUNNER_CODE_REF", "a" * 40)
    monkeypatch.setenv("WORK_UNIT_MODEL_BASE_URL", "https://route.example/v1")
    monkeypatch.setenv("WORK_UNIT_MODEL_TOKEN", "fixture-route-auth")
    monkeypatch.setenv("WORK_UNIT_MODEL_MAX_OUTPUT_TOKENS", "17")
    calls = []
    release = Event()
    original_future = runner_model.Future

    class CancelOnComplete(original_future):
        def set_result(self, result):
            super().set_result(result)
            if len(calls) == 2:
                signal.raise_signal(signal.SIGTERM)

    if interruption == "cancel-complete":
        # Finish the request before the caller checks the cancellation event.
        # The production signal handler runs on the same thread in this test.
        monkeypatch.setattr(runner_model, "Future", CancelOnComplete)
        monkeypatch.setattr(
            runner_model,
            "Thread",
            lambda *, target, daemon: SimpleNamespace(start=target),
        )

    def open_route(request, *, timeout):
        assert request.full_url == "https://route.example/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer fixture-route-auth"
        assert 0 < timeout <= 30
        body = json.loads(request.data)
        assert body["model"] == "fixture-model"
        assert body["max_completion_tokens"] == 17
        calls.append(json.loads(body["messages"][-1]["content"]))
        if len(calls) == 2 and interruption == "quota":
            raise HTTPError(
                request.full_url,
                429,
                "fixture quota",
                {"Retry-After": "4"},
                io.BytesIO(),
            )
        if len(calls) == 2 and interruption == "http":
            raise IncompleteRead(b"")
        if len(calls) == 2 and isinstance(interruption, int):
            signal.raise_signal(interruption)
            release.wait(5)
        reply = json.dumps({"passed": calls[-1]["instructions"]})
        result = {
            "choices": [{"message": {"content": reply}}],
            "model": "fixture-model",
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "prompt_tokens_details": {"cached_tokens": 3},
            },
        }
        if len(calls) == 2 and interruption == "model":
            result["model"] = "another-model"
        if len(calls) == 2 and interruption == "length":
            result["choices"][0].update(finish_reason="length", message={"content": ""})
        if len(calls) == 2 and interruption == "usage":
            result["usage"] = None
        return io.StringIO(json.dumps(result))

    monkeypatch.setattr(
        runner_model, "build_opener", lambda *_args: SimpleNamespace(open=open_route)
    )
    unit = {
        **VECTORS[0]["unit"],
        "app": "searchlight",
        "command": "insight-unit",
        "code_ref": code_ref(),
    }
    bundle = tmp_path / "bundle"
    payloads = [{"instructions": "first"}, {"instructions": "second"}]
    content = json.dumps(payloads).encode()
    files = {"calls.json": content}
    unit["bundle"] = {
        "files": [{"path": "calls.json", "sha256": hashlib.sha256(content).hexdigest()}]
    }
    unit["unit_id"] = unit_id(unit)
    write_bundle(bundle, unit, files)
    args = ["insight", "unit", "run", "--bundle", str(bundle), "--out"]
    monkeypatch.setenv("WORK_UNIT_ATTEMPT", "1")
    cancel_signal = (
        signal.SIGTERM if interruption == "cancel-complete" else interruption
    )
    previous = (
        signal.getsignal(cancel_signal) if isinstance(cancel_signal, int) else None
    )
    try:
        expected = 3 if previous is not None else 2 if interruption == "quota" else 1
        assert main([*args, str(tmp_path / "out-1")]) == expected
    finally:
        release.set()
    if previous is not None:
        assert signal.getsignal(cancel_signal) == previous
    held = read_json(tmp_path / "out-1/result.json")
    validate("runner-result", held)
    if expected == 2:
        assert held["reason"] == "provider_quota_exhausted"
        assert held["retry_at"] is not None
    elif expected == 1:
        assert held["reason"] == {
            "http": "provider_unavailable",
            "model": "model_pin_mismatch",
            "length": "max_output_tokens_exhausted",
        }.get(interruption, "runner_failure")
    else:
        assert held["status"] == "cancelled"
    assert held["checkpoint"] == read_json(tmp_path / "out-1/checkpoint.json")
    assert held["usage"] == read_json(tmp_path / "out-1/usage.json")
    assert len(held["usage"]) == (2 if interruption == "cancel-complete" else 1)
    write_bundle(bundle, unit, files, held["checkpoint"], held["usage"])
    monkeypatch.setenv("WORK_UNIT_ATTEMPT", "2")
    assert main([*args, str(tmp_path / "out-2")]) == 0
    result = read_json(tmp_path / "out-2/result.json")
    validate("runner-result", result)
    assert result["usage"][: len(held["usage"])] == held["usage"]
    assert result["usage"][1]["tokens_in"] == 10
    assert result["usage"][1]["tokens_cached"] == 3
    assert result["usage"][1]["tokens_cache_write"] is None
    assert calls == (
        payloads if interruption == "cancel-complete" else [*payloads, payloads[1]]
    )


@pytest.mark.parametrize("committed_progress", [False, True])
def test_runner_failure_recovers_verified_checkpoint(
    tmp_path, monkeypatch, committed_progress
):
    from sew.kernel import local
    from sew.kernel.runner import PROGRESS, result_for, write_result

    digest = "a" * 64
    first = {
        "call_digest": digest,
        "model": "fixture-model",
        "tokens_in": 3,
        "tokens_out": 0,
        "tokens_cached": 1,
        "tokens_cache_write": 2,
        "billing_basis": "local",
    }
    checkpoint, usage = {digest: {"reply": "known"}}, [first]
    if committed_progress:
        second_digest = "b" * 64
        checkpoint[second_digest] = {"reply": "new"}
        usage.append({**first, "call_digest": second_digest})

    def invalid_result(_bundle, out, attempt, _controls):
        if committed_progress:
            write_json(out / PROGRESS, {"checkpoint": checkpoint, "usage": usage})
            raise RuntimeError("output export failed")
        invalid = {**first, "tokens_cached": 2}
        return write_result(
            out,
            result_for(
                attempt, {digest: {"reply": "known"}}, [invalid], status="succeeded"
            ),
        )

    unit = fixture_unit(tmp_path / "bundle")
    write_bundle(tmp_path / "bundle", unit, {}, {digest: {"reply": "known"}}, [first])
    monkeypatch.setattr(local, "run_fixture", invalid_result)
    with LocalKernel() as kernel:
        kernel.submit(unit, tmp_path / "bundle")
        assert awaited(kernel, unit, "failed")["reason"] == "runner_failure"
        result = kernel.collect(unit["app"], unit["unit_id"], tmp_path / "out")
    assert result["checkpoint"] == checkpoint
    assert result["usage"] == usage
    assert result["outputs"] == []


@pytest.mark.parametrize("second_held", [False, True])
def test_broker_fallback_after_execution_hold(monkeypatch, second_held):
    from sew.kernel import local
    from sew.kernel.runner import RunnerStop

    classes = ["first", "second"]

    def credentials(names, *, model, consumer):
        return {"worker_class": names[0], "model": model, "harness": "codex"}

    def judge(unit, harness, cancelled, *, harness_auth, worker_class_auth):
        worker = worker_class_auth()["worker_class"]

        def call(payload, tokens, seconds):
            if worker == "first" or second_held:
                reset = "2027-01-02" if worker == "first" else "2027-01-01"
                raise RunnerStop(
                    "held", "provider_quota_exhausted", reset + "T00:00:00Z"
                )
            return Reply({"worker": worker}, 1, 1)

        return call

    monkeypatch.setattr(
        local,
        "worker_class_sdk",
        lambda: SimpleNamespace(
            resolve_worker_class=lambda name, model: {"harness": "codex"},
            worker_class_auth=credentials,
        ),
    )
    monkeypatch.setattr(local, "judge_model", judge)
    with LocalKernel() as kernel:
        unit = {
            "app": "searchlight",
            "model": "fixture-model",
            "worker_classes": classes,
        }
        call = kernel._model(unit, Event())
        if second_held:
            with pytest.raises(RunnerStop) as held:
                call({}, 10, 5)
            assert held.value.retry_at == "2027-01-01T00:00:00Z"
        else:
            assert call({}, 10, 5).value == {"worker": "second"}


def test_terminal_state_releases_capacity_before_result_arrives(tmp_path):
    clock = FakeClock()

    class DelayedResultKernel(SubmissionKernel):
        def collect(self, app, unit_id, out_dir):
            if unit_id == "a" and clock.time == 0:
                raise KernelError("result_unavailable", "Result upload is pending")
            return super().collect(app, unit_id, out_dir)

    kernel = DelayedResultKernel(clock, cap=2, refuses={"b": 1}, delay=60)
    plan = [
        PlannedUnit({"app": "fixture", "unit_id": uid}, tmp_path, tmp_path / uid)
        for uid in "ab"
    ]
    assert (
        len(
            list(
                run_units(kernel, "fixture", plan, clock=clock.clock, sleep=clock.sleep)
            )
        )
        == 2
    )
    assert kernel.submissions == [("a", 0), ("b", 0), ("b", 0)]


def test_lookup_requires_app_and_does_not_cross_apps(tmp_path):
    unit = fixture_unit(tmp_path / "bundle", scenario={"pause": "queued"})
    with LocalKernel() as kernel:
        kernel.submit(unit, tmp_path / "bundle")
        for app, code in [
            ("searchlight", "unknown_unit"),
            ("unknown-app", "invalid_request"),
            (None, "invalid_request"),
        ]:
            with pytest.raises(KernelError) as lookup:
                kernel.observe(app, unit["unit_id"])
            assert lookup.value.code == code


@pytest.mark.parametrize("reset_offset", [None, -5, 2, 3600])
def test_local_hold_relaunch_and_cleanup(tmp_path, monkeypatch, reset_offset):
    from datetime import UTC, datetime

    from sew.kernel.runner import RunnerStop

    monkeypatch.setenv("WORK_UNIT_RUNNER_CODE_REF", "fixture-ref")
    clock = FakeClock()
    clock.time = 1_800_000_000
    started = clock.time
    reset = (
        datetime.fromtimestamp(started + reset_offset, UTC).isoformat()
        if reset_offset is not None
        else None
    )
    launch_times = []
    progressed = False

    def factory(_unit, _cancelled):
        def call(payload, _tokens, _seconds):
            if payload["call"] == 0 and progressed:
                return Reply({"committed": True}, 1, 1)
            launch_times.append(clock.time)
            reason = "sign_in_required" if reset is None else "provider_quota_exhausted"
            dated_reset = reset
            if reset_offset == 2:
                dated_reset = datetime.fromtimestamp(clock.time + 2, UTC).isoformat()
            raise RunnerStop("held", reason, dated_reset)

        return call

    unit = {
        **VECTORS[0]["unit"],
        "app": "searchlight",
        "command": "insight-unit",
        "code_ref": code_ref(),
        "budget": {"max_calls": 2, "max_tokens": 100, "deadline_seconds": 30},
    }
    files = {"calls.json": b'[{"call":0},{"call":1}]'}
    unit["bundle"] = {
        "files": [
            {"path": name, "sha256": hashlib.sha256(data).hexdigest()}
            for name, data in files.items()
        ]
    }
    unit["unit_id"] = unit_id(unit)
    bundle = tmp_path / "bundle"
    write_bundle(bundle, unit, files)
    with LocalKernel(
        model_factory=factory,
        worker_models={name: [unit["model"]] for name in unit["worker_classes"]},
        max_inflight=1,
        wall_clock=clock.clock,
    ) as kernel:
        # Drive the real scheduler step with a fake clock and real attempt threads.
        monkeypatch.setattr(kernel, "_schedule", lambda: None)
        kernel.submit(unit, bundle)
        entry = kernel._units[unit["app"], unit["unit_id"]]
        with kernel._lock:
            kernel._advance(entry)
        awaited(kernel, unit, "held")
        other = {**unit, "job": "another-unit"}
        other["unit_id"] = unit_id(other)
        write_bundle(tmp_path / "other", other, files)
        with pytest.raises(KernelError) as refused:
            kernel.submit(other, tmp_path / "other")
        assert refused.value.code == "at_capacity"

        def resume(after, attempt):
            clock.sleep(after - 1)
            with kernel._lock:
                kernel._advance(entry)
                assert entry.status == "held"
                clock.sleep(1)
                kernel._advance(entry)
                assert entry.status == "queued"
                kernel._advance(entry)
            awaited(kernel, unit, "held", attempt)
            assert not list((kernel._root / unit["app"] / unit["unit_id"]).iterdir())

        delays = [30, 60, 120, 240, 480] + [900] * 20
        if reset_offset == 3600:
            delays[0] = reset_offset
        for attempt, delay in enumerate(delays, 2):
            resume(delay, attempt)
        assert len(launch_times) == len(delays) + 1
        assert [b - a for a, b in zip(launch_times, launch_times[1:])] == delays
        assert launch_times[-1] - started >= 5 * 3600
        progressed = True
        resume(900, len(delays) + 2)
        assert len(entry.checkpoint) == 1
        resume(30, len(delays) + 3)
        assert launch_times[-1] - launch_times[-2] == 30


@pytest.mark.parametrize("target", ["_run", "_schedule_pending"])
def test_local_scheduler_survives_thread_start_failure(tmp_path, monkeypatch, target):
    original_start = Thread.start
    failed = False

    def start(thread):
        nonlocal failed
        if not failed and thread.name.endswith(f"({target})"):
            failed = True
            raise RuntimeError("can't start new thread")
        original_start(thread)

    monkeypatch.setattr(Thread, "start", start)
    bundle = tmp_path / "bundle"
    unit = fixture_unit(bundle)
    with LocalKernel() as kernel:
        state = kernel.submit(unit, bundle)
        if target == "_schedule_pending":
            assert (state["status"], state["reason"]) == ("failed", "runner_failure")
        assert awaited(kernel, unit, "failed")["reason"] == "runner_failure"
        second_bundle = tmp_path / "second"
        second = fixture_unit(second_bundle, changes={"job": "second"})
        kernel.submit(second, second_bundle)
        awaited(kernel, second, "succeeded")


def test_submission_paces_dated_hold_and_retries_poll_errors(tmp_path):
    clock = FakeClock()
    submit_attempts = []

    class HeldKernel(SubmissionKernel):
        observations = []
        collections = []

        def submit(self, unit, bundle_dir, **kwargs):
            submit_attempts.append(clock.time)
            if len(submit_attempts) <= 2:
                raise KernelError("internal_error", "transient submit error")
            return super().submit(unit, bundle_dir, **kwargs)

        def observe(self, app, unit_id):
            self.observations.append(clock.time)
            if len(self.observations) <= 2:
                raise KernelError("internal_error", "transient observe error")
            if clock.time < 123:
                return {
                    "status": "held",
                    "attempt": 1,
                    "retry_at": "1970-01-01T00:02:03Z",
                }
            return super().observe(app, unit_id)

        def collect(self, app, unit_id, out_dir):
            self.collections.append(clock.time)
            if len(self.collections) <= 2:
                raise KernelError("internal_error", "transient collect error")
            return super().collect(app, unit_id, out_dir)

    kernel = HeldKernel(clock, cap=1, refuses={}, delay=None)
    item = PlannedUnit({"app": "fixture", "unit_id": "a"}, tmp_path, tmp_path / "a")
    assert (
        len(
            list(
                run_units(
                    kernel,
                    "fixture",
                    [item],
                    clock=clock.clock,
                    wall_clock=clock.clock,
                    sleep=clock.sleep,
                )
            )
        )
        == 1
    )
    assert submit_attempts == [0, 1, 3]
    assert kernel.submissions == [("a", 3)]
    assert kernel.observations == [3, 4, 6, 66, 123]
    assert kernel.collections == [123, 124, 126]


@pytest.mark.parametrize("stale", [False, True])
def test_submission_stops_retrying_a_missing_terminal_result(tmp_path, stale):
    clock = FakeClock()
    attempts = []

    class MissingResultKernel(SubmissionKernel):
        def observe(self, app, unit_id):
            return {"status": "succeeded", "attempt": 2}

        def collect(self, app, unit_id, out_dir):
            attempts.append(clock.time)
            if stale:
                return {"status": "succeeded", "attempt": 1}
            raise KernelError("result_unavailable", "Missing result")

    kernel = MissingResultKernel(clock, cap=1, refuses={}, delay=None)
    item = PlannedUnit({"app": "fixture", "unit_id": "a"}, tmp_path, tmp_path / "a")
    with pytest.raises(KernelError, match="Missing result|Result does not match"):
        list(run_units(kernel, "fixture", [item], clock=clock.clock, sleep=clock.sleep))
    assert attempts == [0, 1, 3, 7]


@pytest.mark.parametrize(
    "diagnostic",
    [
        "You exceeded your current quota: insufficient_quota",
        "Credit balance is too low",
    ],
)
def test_harness_quota_diagnostics_hold_work_unit(monkeypatch, diagnostic):
    from sew import judge_transport
    from sew.kernel.model import judge_model
    from sew.kernel.runner import RunnerStop
    from sew.live_harness import ProcessOutcome

    monkeypatch.setattr(
        judge_transport,
        "spawn_and_capture",
        lambda *args, **kwargs: ProcessOutcome(
            events=[
                {
                    "event": {
                        "type": "result",
                        "subtype": "error",
                        "result": diagnostic,
                        "is_error": True,
                    }
                }
            ],
            exit_code=1,
        ),
    )
    model = judge_model(
        VECTORS[0]["unit"], "claude-code", Event(), harness_auth="account"
    )
    with pytest.raises(RunnerStop) as caught:
        model({}, 100, 10)
    assert (caught.value.status, caught.value.reason) == (
        "held",
        "provider_quota_exhausted",
    )


def test_claude_reply_model_excludes_auxiliary_usage_model(monkeypatch):
    from sew import judge_transport
    from sew.kernel.model import judge_model
    from sew.live_harness import ProcessOutcome

    unit = VECTORS[0]["unit"]
    pin = unit["model"]
    events = [
        {
            "type": "assistant",
            "message": {
                "model": pin,
                "content": [{"type": "text", "text": '{"ok":true}'}],
            },
        },
        {
            "type": "result",
            "subtype": "success",
            "result": '{"ok":true}',
            "usage": {"input_tokens": 10, "output_tokens": 2},
            "modelUsage": {pin: {}, "auxiliary-model": {}},
        },
    ]
    monkeypatch.setattr(
        judge_transport,
        "spawn_and_capture",
        lambda *args, **kwargs: ProcessOutcome(
            events=[{"event": event} for event in events],
            exit_code=0,
        ),
    )
    model = judge_model(unit, "claude-code", Event(), harness_auth="account")
    assert model({}, 100, 10).model == pin


def test_command_kernel_logs_scrubbed_stderr_on_invalid_reply(caplog):
    command = CommandKernel(
        [
            sys.executable,
            "-c",
            "import sys; print('Authorization: Bearer fixture-secret\\nbackend unavailable', file=sys.stderr)",
        ]
    )
    with pytest.raises(KernelError) as error:
        command.observe("searchlight", "a" * 64)
    assert error.value.code == "internal_error"
    assert "backend unavailable" in caplog.text
    assert "fixture-secret" not in caplog.text


@pytest.mark.parametrize(
    "message, code",
    [
        (MATERIALIZATION_FAILED, "result_unavailable"),
        ("Output path is invalid.", "invalid_request"),
    ],
)
def test_command_kernel_normalizes_legacy_collect_failure(tmp_path, message, code):
    response = json.dumps({"error": {"code": "invalid_request", "message": message}})
    command = CommandKernel(
        [sys.executable, "-c", f"import sys; print({response!r}); sys.exit(1)"]
    )
    with pytest.raises(KernelError) as caught:
        command.collect("searchlight", "a" * 64, tmp_path)
    assert caught.value.code == code


@pytest.mark.parametrize(
    "pin, served, matches",
    [
        ("claude-sonnet-4-5", "claude-sonnet-4-5-20250929", True),
        ("gpt-4.1", "gpt-4.1-2025-04-14", True),
        ("gpt-4.1-2025-04-14", "gpt-4.1-2025-04-15", False),
        ("gpt-4.1", "gpt-4.1-mini-2025-04-14", False),
    ],
)
def test_model_snapshot_matches_only_its_undated_pin(pin, served, matches):
    from sew.kernel.runner import model_matches_pin

    assert model_matches_pin(pin, served) is matches


@pytest.mark.parametrize(
    "harness,login", [("codex", False), ("codex", True), ("claude-code", False)]
)
def test_environment_credentials_reach_isolated_child(
    tmp_path, monkeypatch, harness, login
):
    from sew import judge_transport
    from sew.live_harness import ProcessOutcome

    monkeypatch.setenv("WORK_UNIT_HARNESS", harness)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("WORK_UNIT_CODEX_AUTH_JSON", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    if login:
        (tmp_path / "auth.json").write_text(
            '{"tokens":{"access_token":"fixture-key"}}', encoding="utf-8"
        )
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    else:
        monkeypatch.setenv("OPENAI_API_KEY", "fixture-key")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "fixture-token")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("HTTPS_PROXY", "https://proxy.example")
    monkeypatch.setenv("NODE_EXTRA_CA_CERTS", "/fixture/ca.pem")
    seen = {}

    def spawn(*args, env, **kwargs):
        seen.update(env)
        if harness == "codex":
            assert (Path(env["CODEX_HOME"]) / "auth.json").is_file() is login
            events = [
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": '{"echo":"fixture-key"}'},
                },
                {
                    "type": "turn.completed",
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                },
            ]
        else:
            events = [
                {
                    "type": "result",
                    "subtype": "success",
                    "result": '{"echo":"fixture-token"}',
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                }
            ]
        return ProcessOutcome(
            exit_code=0, events=[{"event": event} for event in events]
        )

    monkeypatch.setattr(judge_transport, "spawn_and_capture", spawn)
    unit = {"stage": "cluster", "model": "fixture", "allow_model_change": False}
    reply = kernel_model.environment_model(unit, Event())({}, 10, 5)
    assert reply.value == {"echo": "<redacted:broker-token>"}
    assert seen["HTTPS_PROXY"] == "https://proxy.example"
    assert seen["NODE_EXTRA_CA_CERTS"] == "/fixture/ca.pem"
    assert "OPENAI_API_KEY" not in seen
    if harness == "codex":
        assert seen.get("CODEX_API_KEY") == (None if login else "fixture-key")
        assert "ANTHROPIC_AUTH_TOKEN" not in seen
    else:
        assert seen["ANTHROPIC_AUTH_TOKEN"] == "fixture-token"
        assert seen["ANTHROPIC_BASE_URL"] == "https://gateway.example"


@pytest.mark.parametrize("outcome", ["success", "failure", "cancelled", "api-key"])
def test_rubric_unit_uses_private_vended_codex_login(
    monkeypatch, tmp_path, caplog, capsys, outcome
):
    from sew import judge_transport
    from sew.kernel.runner import RunnerStop
    from sew.live_harness import ProcessOutcome

    auth = {
        "auth_mode": "chatgpt",
        "tokens": {
            "access_token": "synthetic-access-secret",
            "refresh_token": "synthetic-refresh-secret",
            "id_token": "synthetic-id-secret",
        },
        "last_refresh": "2026-01-01T00:00:00Z",
    }
    login = json.dumps(auth)
    for name in ("WORK_UNIT_MODEL_BASE_URL", "WORK_UNIT_MODEL_TOKEN", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("WORK_UNIT_HARNESS", "codex")
    monkeypatch.setenv("WORK_UNIT_CODEX_AUTH_JSON", login)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    original = tmp_path / "auth.json"
    original.write_text('{"tokens":{"access_token":"other-fixture"}}')
    if outcome == "api-key":
        monkeypatch.setenv("OPENAI_API_KEY", "synthetic-api-key")
    homes = []
    cancelled = Event()

    def spawn(*args, cwd, env, cancel_event, **kwargs):
        home = Path(env["CODEX_HOME"])
        homes.append(home)
        assert home.is_relative_to(cwd) and home != tmp_path
        assert "WORK_UNIT_CODEX_AUTH_JSON" not in env
        assert "OPENAI_API_KEY" not in env
        path = home / "auth.json"
        if outcome == "api-key":
            assert env["CODEX_API_KEY"] == "synthetic-api-key"
            assert not path.exists()
        else:
            assert "CODEX_API_KEY" not in env
            assert read_json(path) == auth
            assert stat.S_IMODE(home.stat().st_mode) == 0o700
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
        if outcome == "failure":
            raise RuntimeError("synthetic spawn failure")
        if outcome == "cancelled":
            cancel_event.set()
            return ProcessOutcome(cancelled=True)
        echo = "synthetic-api-key" if outcome == "api-key" else login
        (cwd / "last.txt").write_text(json.dumps({"echo": echo}))
        event = {
            "type": "turn.completed",
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        return ProcessOutcome(exit_code=0, events=[{"event": event}])

    monkeypatch.setattr(judge_transport, "spawn_and_capture", spawn)
    unit = {
        "stage": "rubric-agreement",
        "rubric_harness": "codex",
        "model": "fixture",
        "allow_model_change": False,
    }
    call = kernel_model.environment_model(unit, cancelled)
    if outcome == "failure":
        with pytest.raises(RuntimeError, match="synthetic spawn failure") as error:
            call({}, 10, 5)
        result = str(error.value)
    elif outcome == "cancelled":
        with pytest.raises(RunnerStop, match="^cancelled$") as error:
            call({}, 10, 5)
        result = str(error.value)
    else:
        result = call({}, 10, 5)
        assert result.value == {"echo": "<redacted:broker-token>"}
    [home] = homes
    assert not home.exists()
    assert read_json(original) == {"tokens": {"access_token": "other-fixture"}}
    output = f"{result!r} {caplog.text} {capsys.readouterr()}"
    for secret in (login, *auth["tokens"].values(), "synthetic-api-key"):
        assert secret not in output


def test_invalid_vended_codex_login_holds_even_with_existing_login(
    monkeypatch, tmp_path, caplog, capsys
):
    from sew.kernel.runner import RunnerStop

    for name in ("WORK_UNIT_MODEL_BASE_URL", "WORK_UNIT_MODEL_TOKEN", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    invalid = '{"tokens":"invalid-fixture-secret"'
    monkeypatch.setenv("WORK_UNIT_HARNESS", "codex")
    monkeypatch.setenv("WORK_UNIT_CODEX_AUTH_JSON", invalid)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    (tmp_path / "auth.json").write_text('{"tokens":{"access_token":"fixture-login"}}')
    with pytest.raises(RunnerStop, match="^sign_in_required$") as stopped:
        kernel_model.environment_model({}, Event())
    assert stopped.value.status == "held"
    assert (
        "invalid-fixture-secret"
        not in f"{stopped.value} {caplog.text} {capsys.readouterr()}"
    )


@pytest.mark.parametrize("direct_hold", [False, True])
def test_local_resolves_backup_only_after_direct_hold(monkeypatch, direct_hold):
    from sew.kernel import local
    from sew.kernel.runner import RunnerStop

    looked_up = []

    def resolve(name, *, model):
        looked_up.append(name)
        return {"harness": "codex"}

    def judge(unit, harness, cancelled, **options):
        def call(payload, tokens, seconds):
            if harness == "claude-code" and direct_hold:
                raise RunnerStop("held", "provider_quota_exhausted")
            return Reply({"harness": harness}, 1, 1)

        return call

    monkeypatch.setattr(
        local,
        "worker_class_sdk",
        lambda: SimpleNamespace(
            resolve_worker_class=resolve,
            worker_class_auth=lambda names, **kwargs: {
                "worker_class": names[0],
                "harness": "codex",
                "model": kwargs["model"],
            },
        ),
    )
    monkeypatch.setattr(local, "judge_model", judge)
    with LocalKernel() as kernel:
        unit = {
            "app": "searchlight",
            "model": "fixture",
            "worker_classes": ["claude-code", "backup"],
        }
        value = kernel._model(unit, Event())({}, 10, 5).value
    assert looked_up == (["backup"] if direct_hold else [])
    assert value["harness"] == ("codex" if direct_hold else "claude-code")


@pytest.mark.parametrize(
    "phase,error",
    [
        ("resolve", LookupError),
        ("resolve", ValueError),
        ("resolve", TimeoutError),
        ("auth", TimeoutError),
        ("auth", ConnectionError),
        ("run", None),
    ],
)
def test_local_preserves_hold_when_backup_fails(monkeypatch, caplog, phase, error):
    from sew.kernel import local
    from sew.kernel.runner import RunnerStop

    retry_at = "2026-12-23T08:00:00Z"

    def resolve(name, *, model):
        if phase == "resolve":
            raise error
        return {"harness": "codex"}

    def auth(names, *, model, consumer):
        if phase == "auth":
            raise error
        return {"worker_class": names[0], "harness": "codex", "model": model}

    def judge(unit, harness, cancelled, **options):
        def call(payload, tokens, seconds):
            if harness == "codex":
                raise RunnerStop("failed", "provider_unavailable")
            raise RunnerStop("held", "provider_quota_exhausted", retry_at)

        return call

    monkeypatch.setattr(
        local,
        "worker_class_sdk",
        lambda: SimpleNamespace(resolve_worker_class=resolve, worker_class_auth=auth),
    )
    monkeypatch.setattr(local, "judge_model", judge)
    with LocalKernel() as kernel, pytest.raises(RunnerStop) as stopped:
        unit = {
            "app": "searchlight",
            "model": "fixture",
            "worker_classes": ["claude-code", "backup"],
        }
        kernel._model(unit, Event())({}, 10, 5)
    assert stopped.value.status == "held"
    assert stopped.value.reason == "provider_quota_exhausted"
    assert stopped.value.retry_at == retry_at
    operation = {"resolve": "resolve", "auth": "authenticate", "run": "run"}[phase]
    assert f"Could not {operation} fallback worker class backup" in caplog.text


@pytest.mark.parametrize("phase", ["resolve", "auth"])
@pytest.mark.parametrize("recovers", [False, True])
def test_local_retries_transient_host_failures(tmp_path, monkeypatch, phase, recovers):
    from sew.kernel import local
    from sew.kernel.runner import RunnerStop

    attempts = []

    def fail_then_recover():
        attempts.append(1)
        if not recovers or len(attempts) < 3:
            raise TimeoutError

    def resolve(name, *, model):
        if phase == "resolve":
            fail_then_recover()
        return {"harness": "codex"}

    def auth(names, *, model, consumer):
        if phase == "auth":
            fail_then_recover()
        return {"worker_class": names[0], "model": model, "harness": "codex"}

    monkeypatch.setattr(
        local,
        "worker_class_sdk",
        lambda: SimpleNamespace(
            resolve_worker_class=resolve,
            worker_class_auth=auth,
        ),
    )
    monkeypatch.setattr(
        local, "judge_model", lambda *a, **kw: lambda *a: Reply({}, 1, 1)
    )
    with LocalKernel() as kernel:
        unit = {"app": "searchlight", "model": "fixture", "worker_classes": ["worker"]}
        call = kernel._model(unit, Event())
        if recovers:
            assert call({}, 10, 5).value == {}
        else:
            with pytest.raises(RunnerStop) as stopped:
                call({}, 10, 5)
            assert stopped.value.reason == "provider_unavailable"
        assert len(attempts) == 3
        if phase == "resolve" and not recovers:
            attempts.clear()
            bundle = tmp_path / "bundle"
            proposal = fixture_unit(
                bundle,
                changes={
                    **unit,
                    "command": "insight-unit",
                    "code_ref": code_ref(),
                },
            )
            with pytest.raises(KernelError) as rejected:
                kernel.submit(proposal, bundle)
            assert rejected.value.code == "internal_error"
            assert len(attempts) == 3


@pytest.mark.parametrize("recovers", [False, True])
def test_code_ref_retries_git_timeouts(tmp_path, monkeypatch, recovers):
    from sew.kernel import runner

    (tmp_path / ".git").mkdir()
    trials = []

    def git(*args, **kwargs):
        trials.append(1)
        if len(trials) == 1 or not recovers:
            raise runner.subprocess.TimeoutExpired("git", 5)
        return "fixture-ref\n"

    monkeypatch.setattr(runner, "module_root", lambda: tmp_path)
    monkeypatch.setattr(runner.subprocess, "check_output", git)
    assert code_ref() == ("fixture-ref" if recovers else None)
    assert len(trials) == (2 if recovers else 3)


@pytest.mark.parametrize(
    "failure", ["host", "network", "ssl", "connect_timeout", "deadline"]
)
def test_route_failure_classification(monkeypatch, failure):
    import errno
    import ssl
    from urllib.error import URLError

    from sew.kernel.runner import RunnerStop

    errors = {
        "host": OSError(errno.EHOSTUNREACH, "host unavailable"),
        "network": OSError(errno.ENETUNREACH, "network unavailable"),
        "ssl": ssl.SSLEOFError("handshake interrupted"),
        "connect_timeout": TimeoutError(errno.ETIMEDOUT, "connect timed out"),
        "deadline": TimeoutError("request timed out"),
    }

    def request(*args, **kwargs):
        raise URLError(errors[failure])

    clock = iter((0, 2 if failure == "deadline" else 0))
    monkeypatch.setattr(kernel_model.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(
        kernel_model, "build_opener", lambda *a: SimpleNamespace(open=request)
    )
    call = kernel_model._route_model(
        {"model": "fixture"}, "https://fixture.example", "token"
    )
    with pytest.raises(RunnerStop) as stopped:
        call({}, 10, 1)
    assert stopped.value.reason == (
        "deadline_exceeded" if failure == "deadline" else "provider_unavailable"
    )


def test_command_kernel_uses_slower_default_poll(tmp_path):
    clock = FakeClock()
    observations = []

    class PollingCommandKernel(SubmissionKernel, CommandKernel):
        def observe(self, app, unit_id):
            observations.append(clock.time)
            if len(observations) < 3:
                return {"status": "running", "attempt": 1}
            return super().observe(app, unit_id)

    kernel = PollingCommandKernel(clock, cap=1, refuses={}, delay=None)
    item = PlannedUnit({"app": "fixture", "unit_id": "a"}, tmp_path, tmp_path / "a")
    assert (
        len(
            list(
                run_units(
                    kernel, "fixture", [item], clock=clock.clock, sleep=clock.sleep
                )
            )
        )
        == 1
    )
    assert observations == [0, 5, 10]


def test_conformance_polls_after_final_sleep_overshoots():
    from sew.kernel.conformance import _Wait

    clock = FakeClock()
    wait = _Wait(1, 1, clock.clock, lambda delay: clock.sleep(delay + 0.01))
    assert wait.until(clock.clock, lambda now: now >= 1, "timed out", interval=1)


@pytest.mark.parametrize("reason", ["internal_error", "host", "os"])
def test_settlement_retries_transient_observe(tmp_path, monkeypatch, capsys, reason):
    from sew.host import HostUnavailable

    clock = FakeClock()
    kernel = TimedConformanceKernel(clock, finish_after=1)
    observe = kernel.observe
    polls = 0

    def intermittent(app, unit_id):
        nonlocal polls
        polls += 1
        if polls == 2:
            raise {
                "internal_error": KernelError("internal_error", "temporary failure"),
                "host": HostUnavailable("private host detail"),
                "os": OSError("temporary failure"),
            }[reason]
        return observe(app, unit_id)

    kernel.observe = intermittent
    args = timed_conformance_cli(
        monkeypatch, tmp_path, kernel, [conformance_vector("first")]
    )
    assert main([*args, "--wait-seconds", "1"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "PASS first"


@pytest.mark.parametrize("admitted", [False, True])
@pytest.mark.parametrize("reason", ["internal_error", "host", "os"])
def test_conformance_cleans_up_ambiguous_submit(
    tmp_path, monkeypatch, capsys, admitted, reason
):
    from sew.host import HostUnavailable

    clock = FakeClock()
    kernel = TimedConformanceKernel(clock, finish_after=60)
    submit, observe = kernel.submit, kernel.observe
    attempted = []

    def ambiguous(unit, bundle_dir):
        attempted.append(unit["unit_id"])
        if len(attempted) == 1:
            if admitted:
                submit(unit, bundle_dir)
            raise {
                "internal_error": KernelError("internal_error", "reply lost"),
                "host": HostUnavailable("reply lost"),
                "os": OSError("reply lost"),
            }[reason]
        kernel.finish_after = 0
        return submit(unit, bundle_dir)

    def state(app, unit_id):
        if unit_id not in kernel.ready:
            raise KernelError("unknown_unit", "missing")
        return observe(app, unit_id)

    kernel.submit, kernel.observe = ambiguous, state
    cancel = kernel.cancel
    kernel.cancel = lambda app, unit_id: (
        cancel(app, unit_id) if unit_id in kernel.ready else state(app, unit_id)
    )
    args = timed_conformance_cli(
        monkeypatch,
        tmp_path,
        kernel,
        [conformance_vector("first"), conformance_vector("next")],
    )
    assert main([*args, "--wait-seconds", "1"]) == 1
    output = capsys.readouterr()
    if reason == "host":
        assert output.err.splitlines() == ["reply lost"]
        assert len(attempted) == 1
    else:
        failure = (
            "step 1 submit returned internal_error"
            if reason == "internal_error"
            else "invalid response or fixture files"
        )
        assert output.out.splitlines()[1:] == [f"FAIL first ({failure})", "PASS next"]
    assert (tmp_path / attempted[0] / "1" / "finish").exists()
