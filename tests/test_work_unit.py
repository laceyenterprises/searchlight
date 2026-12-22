import hashlib
import json
import sys
import time
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

from sew.cli import main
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
    decode_json,
    read_json,
    validate,
    validator,
    write_bundle,
)
from sew.kernel.fixture import run_fixture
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


def test_local_conformance_command(capsys):
    assert main(["insight", "unit", "conformance"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"PASS {vector['name']}" for vector in VECTORS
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


@pytest.fixture
def stateful_command(tmp_path, monkeypatch):
    controls = tmp_path / "controls"
    monkeypatch.setenv("WORK_UNIT_FIXTURE_CONTROL_DIR", str(controls))
    requests = []
    mailbox = tmp_path / "mailbox"
    mailbox.mkdir()
    stop = Event()
    with LocalKernel(fixture_controls=controls) as kernel:

        def serve():
            while not stop.wait(0.005):
                for path in sorted(mailbox.glob("*.request")):
                    op, request = read_json(path)
                    path.unlink()
                    requests.append((op, request))
                    try:
                        result = getattr(kernel, op)(**request)
                        response = [0, result]
                    except KernelError as exc:
                        error = {"code": exc.code, "message": str(exc)}
                        if exc.code == "at_capacity":
                            error["retry_after_seconds"] = exc.retry_after_seconds
                        response = [1, {"error": error}]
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


def test_command_envelopes(tmp_path, stateful_command):
    prefix, requests = stateful_command
    kernel = CommandKernel(prefix)
    unit = fixture_unit(tmp_path / "bundle", changes={"code_ref": "fixture-mismatch"})
    app, uid = unit["app"], unit["unit_id"]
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
        assert lines == [f"PASS {vector['name']}" for vector in VECTORS]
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


def test_runner_cli_refuses_mismatch_before_access(tmp_path, monkeypatch):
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
    assert result["reason"] == "code_ref_mismatch"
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
        file.write_bytes(b"x" * 16385)
    if defect == "symlink":
        file.unlink()
        file.symlink_to(bundle / "unit.json")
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


def test_runner_cli_route_resume(tmp_path, monkeypatch):
    import io
    from urllib.error import HTTPError

    from sew.kernel import model as runner_model

    monkeypatch.setenv("WORK_UNIT_RUNNER_CODE_REF", "a" * 40)
    monkeypatch.setenv("WORK_UNIT_MODEL_BASE_URL", "https://route.example/v1")
    monkeypatch.setenv("WORK_UNIT_MODEL_TOKEN", "fixture-route-auth")
    calls = []

    def open_route(request, *, timeout):
        assert request.full_url == "https://route.example/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer fixture-route-auth"
        assert 0 < timeout <= 30
        body = json.loads(request.data)
        assert body["model"] == "fixture-model"
        calls.append(json.loads(body["messages"][-1]["content"]))
        if len(calls) == 2:
            raise HTTPError(
                request.full_url,
                429,
                "fixture quota",
                {"Retry-After": "4"},
                io.BytesIO(),
            )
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
    assert main([*args, str(tmp_path / "out-1")]) == 2
    held = read_json(tmp_path / "out-1/result.json")
    validate("runner-result", held)
    assert held["reason"] == "provider_quota_exhausted"
    assert held["retry_at"] is not None
    assert len(held["usage"]) == 1
    write_bundle(bundle, unit, files, held["checkpoint"], held["usage"])
    monkeypatch.setenv("WORK_UNIT_ATTEMPT", "2")
    assert main([*args, str(tmp_path / "out-2")]) == 0
    result = read_json(tmp_path / "out-2/result.json")
    validate("runner-result", result)
    assert result["usage"][:1] == held["usage"]
    assert result["usage"][1]["tokens_in"] == 10
    assert result["usage"][1]["tokens_cached"] == 3
    assert result["usage"][1]["tokens_cache_write"] is None
    assert calls == [payloads[0], payloads[1], payloads[1]]


def test_invalid_runner_metering_falls_back_to_verified_checkpoint(
    tmp_path, monkeypatch
):
    from sew.kernel import local
    from sew.kernel.runner import result_for, write_result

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

    def invalid_result(_bundle, out, attempt, _controls):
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
    assert result["checkpoint"] == {digest: {"reply": "known"}}
    assert result["usage"] == [first]
    assert result["outputs"] == []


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
