"""Offline full-stage grading, retry, capacity and replay checks."""

from collections import Counter
from functools import partial
from pathlib import Path
from shutil import copy2, copytree
from threading import Lock
from types import SimpleNamespace

import pytest

from conftest import FakeModel, PAGES, _run
from sew import cli
from sew.insight import grade, grade_units
from sew.insight.grade_replay import compare_grading_trees, replay_grade
from sew.insight.run import read_json, write_json
from sew.kernel import CommandKernel, HostKernel, KernelError, LocalKernel, run_units
from sew.kernel.contract import TERMINAL
from sew.kernel.runner import Reply, RunnerStop
from sew.worker_classes import WorkerClassRole
from test_work_unit import command_fixture

WORKERS = {name: {"fake-1"} for name in ("first", "second")}
ROLES = {
    role: WorkerClassRole(tuple(WORKERS), "fake-1") for role in ("extractor", "judge")
}


class FixtureKernel(LocalKernel):
    metadata = {"name": "Fixture", "version": "1"}

    def __init__(self, *, stop=None, refuse=False, stop_source=None):
        self.release_time = 0
        self.stop = stop
        self.stop_source = stop_source
        self.refuse = refuse
        self.refusals = 0
        self.peak = 0
        self.active = set()
        self.submitted = []
        self.replies = {}
        self.stopped_uid = None
        self.call_lock = Lock()
        super().__init__(
            model_factory=self.fake_model,
            worker_models=WORKERS,
            max_inflight=2,
            wall_clock=lambda: self.release_time,
        )

    def fake_model(self, unit, cancelled):
        uid = unit["unit_id"]
        calls = self.replies.setdefault(uid, [])

        def call(payload, tokens, seconds):
            with self.call_lock:
                if (
                    self.stop in {"first_deadline", "billed_timeout"}
                    and unit["stage"] == "extract"
                    and self.stopped_uid is None
                    and (
                        self.stop_source is None
                        or any(
                            source["url"] == self.stop_source
                            for source in payload.get("sources", [])
                        )
                    )
                ):
                    self.stopped_uid = uid
                    calls.append(payload)
                    if self.stop == "billed_timeout":
                        return Reply(None, 10, 4, error="timed_out")
                    raise RunnerStop("failed", "deadline_exceeded")
                if (
                    self.stop in {"response_not_json", "invalid_schema"}
                    and unit["stage"] == "extract"
                    and (self.stopped_uid is None or self.stopped_uid == uid)
                ):
                    self.stopped_uid = uid
                    calls.append(payload)
                    error = self.stop if self.stop == "response_not_json" else None
                    return Reply({}, 10, 4, error=error)
                if (
                    self.stop
                    and self.stop_source is None
                    and unit["stage"] == "extract"
                    and len(calls) == 1
                    and self.stopped_uid is None
                ):
                    self.stopped_uid = uid
                    if self.stop == "hold":
                        raise RunnerStop("held", "sign_in_required")
                    if self.stop == "cancel":
                        raise RunnerStop("cancelled")
                    if self.stop == "deadline":
                        raise RunnerStop("failed", "deadline_exceeded")
                    raise RunnerStop("failed", "runner_failure")
                reply = FakeModel(calls)(payload)
            return Reply(reply, 10, 4, 2, 1, "local")

        return call

    def submit(self, unit, bundle_dir, retry_after_attempt=None):
        if self.refuse:
            self.refuse = False
            self.refusals += 1
            raise KernelError(
                "at_capacity", "Fixture congestion", retry_after_seconds=1
            )
        state = super().submit(unit, bundle_dir, retry_after_attempt)
        self.submitted.append((unit, retry_after_attempt))
        if state["status"] not in TERMINAL:
            self.active.add(unit["unit_id"])
            self.peak = max(self.peak, len(self.active))
        return state

    def observe(self, app, unit_id):
        state = super().observe(app, unit_id)
        if state["status"] in TERMINAL:
            self.active.discard(unit_id)
        return state

    def collect(self, app, unit_id, out_dir):
        result = super().collect(app, unit_id, out_dir)
        if result["status"] == "held":
            self.release_time = 60
            self._wake.set()
        return {
            **result,
            "worker_class": "second",
            "cost": {
                "billing_basis": ["local"],
                "list_price_equivalent_usd": 0.1,
                "amortized_subscription_usd": None,
            },
        }


@pytest.fixture(autouse=True)
def short_unit_poll(monkeypatch):
    monkeypatch.setattr(
        grade_units, "run_units", partial(run_units, poll_seconds=0.015)
    )


def run_fixture(root, kernel=None, **options):
    run = options.pop("run", None)
    capture = options.pop("capture", PAGES.__getitem__)
    if run is None:
        plan, _ = _run(root)
        run = Path(plan["run_dir"])
    summary = grade.grade_run(
        run,
        extractor=lambda: FakeModel([]),
        judge=lambda: FakeModel([]),
        seed=7,
        set_root=root,
        capture=capture,
        **({"grade_kernel": kernel} if kernel else {}),
        **{"workers": 1, "progress": None, **options},
    )
    return run, summary


def local_model(unit, cancelled):
    return lambda payload, tokens, seconds: Reply(FakeModel([])(payload), 10, 4)


def clone_inputs(source, target):
    target.mkdir(parents=True)
    copy2(source / "manifest.json", target / "manifest.json")
    copytree(source / "cells", target / "cells")
    return target


@pytest.mark.parametrize("extraction", [grade.EXTRACT_V1, grade.EXTRACT_V2])
def test_command_and_local_trees_match_with_bounded_admission(tmp_path, extraction):
    lines = []
    with (
        FixtureKernel(refuse=True) as server,
        command_fixture(tmp_path, server) as (prefix, _),
    ):
        remote, summary = run_fixture(
            tmp_path / "command",
            grade_units.GradeKernel(CommandKernel(prefix), ROLES, 1),
            extraction_version=extraction,
            progress=lines.append,
        )
        assert not summary["errors"]
        assert server.peak == 2 and server.refusals == 1
        assert len(server.submitted) > server.peak
        assert {unit["stage"] for unit, _ in server.submitted} == {
            "extract",
            "cluster",
            "verify",
            "value",
        }
        assert all(
            unit["worker_classes"] == list(WORKERS) for unit, _ in server.submitted
        )
    with LocalKernel(model_factory=local_model, worker_models=WORKERS) as kernel:
        local, summary = run_fixture(
            tmp_path / "command",
            grade_units.GradeKernel(kernel, ROLES),
            extraction_version=extraction,
            run=clone_inputs(remote, tmp_path / "local"),
        )
        assert not summary["errors"]
    direct, summary = run_fixture(
        tmp_path / "command",
        extraction_version=extraction,
        run=clone_inputs(remote, tmp_path / "direct"),
    )
    assert not summary["errors"]
    compare_grading_trees(local / "grading", remote / "grading")
    compare_grading_trees(direct / "grading", remote / "grading")
    assert any("done" in line and "queued" in line for line in lines)
    receipts = read_json(remote / "grading" / "units.json")
    assert all(
        row["worker_class"] == "second" and row["cost"] for row in receipts.values()
    )
    assert all(
        row["worker_class"] is None
        for row in read_json(local / "grading" / "units.json").values()
    )


@pytest.mark.parametrize("stop, status", [("fail", "failed"), ("cancel", "cancelled")])
def test_retry_retains_unit_id_and_terminal_batch_has_no_verdict(
    tmp_path, stop, status
):
    with FixtureKernel(stop=stop) as server:
        config = grade_units.GradeKernel(server, ROLES, 2)
        run, summary = run_fixture(tmp_path, config)
        uid = server.stopped_uid
        assert uid and any(uid in error for error in summary["errors"])
        recorded = read_json(run / "grading" / "units.json")[uid]
        assert recorded["status"] == status and len(recorded["usage"]) == 1
        failed = read_json(
            run / ".grade-units" / "grading" / "plans" / "extract" / f"{uid}.json"
        )
        assert all(
            not (run / "grading" / "extract" / key).exists() for key in failed["tasks"]
        )
        _, summary = run_fixture(tmp_path, config, run=run)
        assert not summary["errors"]
        assert {unit["stage"] for unit, _ in server.submitted} == {
            "extract",
            "cluster",
            "verify",
            "value",
        }
        attempts = [
            (unit["unit_id"], attempt)
            for unit, attempt in server.submitted
            if unit["unit_id"] == uid
        ]
        assert attempts == [(uid, None), (uid, 1)]
        record = read_json(run / "grading" / "units.json")[uid]
        assert record["status"] == "succeeded" and record["attempt"] == 2
        assert len(server.replies[uid]) == len(record["usage"])
        before = len(server.submitted)
        _, summary = run_fixture(tmp_path, config, run=run)
        assert not summary["errors"] and len(server.submitted) == before
        missing = run / "grading" / "extract" / next(iter(failed["tasks"]))
        original = missing.read_bytes()
        missing.unlink()
        _, summary = run_fixture(tmp_path, config, run=run)
        assert not summary["errors"] and summary["model_calls"] == 0
        assert len(server.submitted) == before and missing.read_bytes() == original
    direct, _ = run_fixture(tmp_path, run=clone_inputs(run, tmp_path / "direct"))
    compare_grading_trees(direct / "grading", run / "grading")


@pytest.mark.parametrize("stop, status", [("fail", "failed"), ("cancel", "cancelled")])
def test_retry_replaces_terminal_plan_after_checkout_change(
    tmp_path, monkeypatch, stop, status
):
    with FixtureKernel(stop=stop) as server:
        config = grade_units.GradeKernel(server, ROLES, 2)
        run, summary = run_fixture(tmp_path, config)
        uid = server.stopped_uid
        assert uid and any(uid in error for error in summary["errors"])
        receipts_path = run / "grading" / "units.json"
        original = read_json(receipts_path)[uid]
        assert original["status"] == status and len(original["usage"]) == 1

        new_ref = "9" * 40
        assert new_ref != server._ref
        monkeypatch.setattr(grade_units, "code_ref", lambda: new_ref)
        monkeypatch.setattr("sew.kernel.runner.code_ref", lambda: new_ref)
        # Model a redeployed kernel retaining the original unit state.
        monkeypatch.setattr(server, "_ref", new_ref)
        before = len(server.submitted)
        _, summary = run_fixture(tmp_path, config, run=run)

        assert not summary["errors"]
        replacements = server.submitted[before:]
        assert any(unit["stage"] == "extract" for unit, _ in replacements)
        assert all(
            unit["unit_id"] != uid and unit["code_ref"] == new_ref and attempt is None
            for unit, attempt in replacements
        )
        assert read_json(receipts_path)[uid] == original


def test_host_hold_and_private_replay(tmp_path, monkeypatch):
    def forbid_probe(*args, **kwargs):
        pytest.fail("kernel grading tried a local sign-in probe")

    monkeypatch.setattr(grade, "_preflight_models", forbid_probe)
    lines = []
    with FixtureKernel(stop="hold") as server:
        host = HostKernel(host=type("Host", (), {"kernel": lambda self: server})())
        run, summary = run_fixture(
            tmp_path,
            grade_units.GradeKernel(host, ROLES, 2, save_checkpoints=True),
            progress=lines.append,
        )
        assert not summary["errors"]
        assert any("sign_in_required" in line for line in lines)
        checkpoint = run / ".grade-units" / "grading" / "replay"
        saved = read_json(checkpoint / f"{server.stopped_uid}.json")
        assert saved["attempt"] == 2
        assert len(saved["checkpoint"]) == len(server.replies[server.stopped_uid])
        assert len(saved["checkpoint"]) >= 2
    host_root = tmp_path / "state"
    fresh = tmp_path / "replay"
    iset = grade.load_set(read_json(run / "manifest.json")["set_id"], tmp_path)
    monkeypatch.setattr(grade, "load_set", lambda *args: iset)
    assert (
        cli.main(
            [
                "insight",
                "unit",
                "replay-grade",
                "--run",
                run.name,
                "--host-state-root",
                str(host_root),
                "--checkpoint",
                str(checkpoint),
                "--replay-state-root",
                str(fresh),
            ]
        )
        == 0
    )
    compare_grading_trees(
        run / "grading", fresh / "insight" / "runs" / run.name / "grading"
    )
    file = checkpoint / f"{server.stopped_uid}.json"
    digest, reply = next(iter(saved["checkpoint"].items()))
    row = next(item for item in saved["usage"] if item["call_digest"] == digest)
    missing = {
        **saved,
        "checkpoint": {
            key: value for key, value in saved["checkpoint"].items() if key != digest
        },
        "usage": [item for item in saved["usage"] if item["call_digest"] != digest],
    }
    write_json(file, missing)
    with pytest.raises(grade.InsightError, match="missing replies"):
        replay_grade(
            host_root,
            checkpoint,
            tmp_path / "missing",
            run.name,
            set_root=tmp_path,
            progress=None,
        )
    extra = "f" * 64
    write_json(
        file,
        {
            **saved,
            "checkpoint": {**saved["checkpoint"], extra: reply},
            "usage": [*saved["usage"], {**row, "call_digest": extra}],
        },
    )
    with pytest.raises(grade.InsightError, match="unused replies"):
        replay_grade(
            host_root,
            checkpoint,
            tmp_path / "unused",
            run.name,
            set_root=tmp_path,
            progress=None,
        )

    url = next(iter(read_json(checkpoint.parent / "replay-units.json")["verify"]))
    verdict_file = run / "grading" / "verify" / f"{grade._page_key(url)}.json"
    verdict = read_json(verdict_file)
    verdict["verdicts"]["Claim retained from an earlier verification unit"] = None
    write_json(verdict_file, verdict)
    incremental = tmp_path / "incremental"
    with pytest.raises(grade.InsightError, match="incremental page verification"):
        replay_grade(host_root, checkpoint, incremental, run.name, set_root=tmp_path)
    assert not incremental.exists()


@pytest.mark.parametrize("stop", ["response_not_json", "invalid_schema", "deadline"])
def test_retry_replaces_unusable_or_timed_out_plan(tmp_path, stop):
    with FixtureKernel(stop=stop) as server:
        config = partial(
            grade_units.GradeKernel, server, ROLES, 2, save_checkpoints=True
        )
        run, summary = run_fixture(tmp_path, config(call_timeout=1))
        uid = server.stopped_uid
        reason = "deadline_exceeded" if stop == "deadline" else "grading_reply_unusable"
        assert any(uid in error and reason in error for error in summary["errors"])
        server.stop = None
        before = len(server.submitted)
        _, summary = run_fixture(
            tmp_path, config(call_timeout=2 if stop == "deadline" else 1), run=run
        )
        assert not summary["errors"]
        assert (
            len([unit for unit, _ in server.submitted if unit["unit_id"] == uid]) == 1
        )
        receipts = read_json(run / "grading" / "units.json")
        assert receipts[uid]["status"] == "failed"
        assert len(receipts[uid]["usage"]) == (1 if stop == "deadline" else 2)
        if stop == "deadline":
            for unit, _ in server.submitted[before:]:
                plan = run / ".grade-units" / "grading" / "plans" / unit["stage"]
                assert read_json(plan / f"{unit['unit_id']}.json")["call_timeout"] == 2
            carried = [row for row in receipts.values() if row.get("carried_calls")]
            assert len(carried) == 1 and carried[0]["carried_calls"] == 1
            new_uid = next(key for key, row in receipts.items() if row == carried[0])
            assert len(server.replies[new_uid]) == len(carried[0]["usage"]) - 1
    checkpoint = run / ".grade-units" / "grading" / "replay"
    replay_grade(
        tmp_path / "state",
        checkpoint,
        tmp_path / "replay",
        run.name,
        set_root=tmp_path,
        progress=None,
    )


@pytest.mark.parametrize("retry_timeout", [1, 2])
def test_retry_first_extraction_timeout_with_usage(tmp_path, retry_timeout):
    with FixtureKernel(stop="billed_timeout") as server:
        config = partial(grade_units.GradeKernel, server, ROLES, 2)
        run, summary = run_fixture(tmp_path, config(call_timeout=1))
        uid = server.stopped_uid
        assert any(
            uid in error and "deadline_exceeded" in error for error in summary["errors"]
        )

        server.stop = None
        before = len(server.submitted)
        _, summary = run_fixture(tmp_path, config(call_timeout=retry_timeout), run=run)
        assert not summary["errors"]
        [(replacement, attempt)] = [
            (unit, attempt)
            for unit, attempt in server.submitted[before:]
            if unit["stage"] == "extract"
        ]
        assert replacement["unit_id"] != uid
        assert attempt is None
        assert server.replies[replacement["unit_id"]][0] == server.replies[uid][0]
        receipts = read_json(run / "grading" / "units.json")
        assert len(receipts[uid]["usage"]) == 1
        assert not receipts[replacement["unit_id"]].get("carried_calls")


def test_billed_timeout_keeps_successful_batch_neighbor(tmp_path):
    class SecondCallTimeout(FixtureKernel):
        fail = True

        def fake_model(self, unit, cancelled):
            model = super().fake_model(unit, cancelled)
            uid = unit["unit_id"]

            def call(payload, tokens, seconds):
                if (
                    unit["stage"] == "extract"
                    and self.fail
                    and len(self.replies[uid]) >= 1
                    and self.stopped_uid in (None, uid)
                ):
                    self.stopped_uid = uid
                    self.replies[uid].append(payload)
                    return Reply(None, 10, 4, error="timed_out")
                return model(payload, tokens, seconds)

            return call

    with SecondCallTimeout() as kernel:
        config = grade_units.GradeKernel(kernel, ROLES, 2)
        run, first = run_fixture(tmp_path, config)
        assert any("deadline_exceeded" in error for error in first["errors"])
        old_uid = kernel.stopped_uid
        kernel.fail = False
        _, result = run_fixture(tmp_path, config, run=run)
        assert not result["errors"]
        receipts = read_json(run / "grading" / "units.json")
        [(new_uid, recovered)] = [
            (uid, receipt)
            for uid, receipt in receipts.items()
            if receipt.get("carried_calls")
        ]
        assert recovered["carried_calls"] == 1
        assert recovered["usage"][0] == receipts[old_uid]["usage"][0]
        paid_payloads = kernel.replies[new_uid]
        assert paid_payloads[0] == kernel.replies[old_uid][1]
        assert kernel.replies[old_uid][0] not in paid_payloads


def test_third_timeout_collects_unmerged_replacement(tmp_path, monkeypatch):
    with FixtureKernel(stop="deadline") as kernel:
        config = partial(grade_units.GradeKernel, kernel, ROLES, 2)
        run, summary = run_fixture(tmp_path, config(call_timeout=1))
        assert summary["errors"]
        kernel.stop = None
        old_uid = kernel.stopped_uid
        collect = kernel.collect
        before = len(kernel.submitted)

        def disconnect(app, uid, out):
            result = collect(app, uid, out)
            if uid != old_uid and result["status"] == "succeeded":
                raise KeyboardInterrupt
            return result

        with monkeypatch.context() as patch:
            patch.setattr(kernel, "collect", disconnect)
            with pytest.raises(KeyboardInterrupt):
                run_fixture(tmp_path, config(call_timeout=2), run=run)
        [(replacement, _)] = kernel.submitted[before:]
        uid = replacement["unit_id"]
        assert uid not in read_json(run / "grading" / "units.json")
        # Arrange the stored plans so T1 sorts first independent of unit IDs.
        plans = run / ".grade-units" / "grading" / "plans" / "extract"
        (plans / f"{old_uid}.json").rename(plans / "0.json")
        before = len(kernel.submitted)

        def missing_source(app, uid, out):
            assert uid != old_uid, (
                "an active replacement supersedes the deadline result"
            )
            return collect(app, uid, out)

        monkeypatch.setattr(kernel, "collect", missing_source)
        _, summary = run_fixture(tmp_path, config(call_timeout=3), run=run)
        assert not summary["errors"]
        assert all(unit["stage"] != "extract" for unit, _ in kernel.submitted[before:])
        assert read_json(run / "grading" / "units.json")[uid]["status"] == "succeeded"


def test_missing_deadline_result_starts_replacement(tmp_path, monkeypatch):
    with FixtureKernel(stop="deadline") as kernel:
        config = grade_units.GradeKernel(kernel, ROLES, 2)
        run, summary = run_fixture(tmp_path, config)
        assert summary["errors"]
        old_uid = kernel.stopped_uid
        receipts_path = run / "grading" / "units.json"
        old_receipt = read_json(receipts_path)[old_uid]
        collect = kernel.collect

        def missing_source(app, uid, out):
            if uid == old_uid:
                raise KernelError("result_unavailable", "Missing test result")
            return collect(app, uid, out)

        monkeypatch.setattr(kernel, "collect", missing_source)
        kernel.stop = None
        _, summary = run_fixture(tmp_path, config, run=run)
        assert not summary["errors"]
        assert read_json(receipts_path)[old_uid] == old_receipt


@pytest.mark.parametrize(
    "failure", ["provider_unavailable", "cancelled", "max_calls_exhausted"]
)
def test_deadline_replacement_retries_terminal_attempt(tmp_path, failure):
    class ReplacementFailure(FixtureKernel):
        fail_next = False

        def fake_model(self, unit, cancelled):
            model = super().fake_model(unit, cancelled)

            def call(payload, tokens, seconds):
                if self.fail_next and unit["stage"] == "extract":
                    self.fail_next = False
                    if failure == "cancelled":
                        raise RunnerStop("cancelled")
                    raise RunnerStop("failed", failure)
                return model(payload, tokens, seconds)

            return call

    with ReplacementFailure(stop="deadline") as kernel:
        config = partial(grade_units.GradeKernel, kernel, ROLES, 2)
        run, summary = run_fixture(
            tmp_path, config(call_timeout=1), extract_mode="per-result"
        )
        assert any("deadline_exceeded" in error for error in summary["errors"])
        kernel.stop = None
        kernel.fail_next = failure != "max_calls_exhausted"
        before = len(kernel.submitted)
        _, summary = run_fixture(
            tmp_path,
            config(call_timeout=2),
            run=run,
            extract_mode="per-result",
            max_model_calls=1,
        )
        [(replacement, attempt)] = kernel.submitted[before:]
        assert attempt is None
        uid = replacement["unit_id"]
        assert any(uid in error and failure in error for error in summary["errors"])
        receipts = read_json(run / "grading" / "units.json")
        assert receipts[uid]["carried_calls"] == 1

        before = len(kernel.submitted)
        _, summary = run_fixture(
            tmp_path,
            config(call_timeout=2),
            run=run,
            extract_mode="per-result",
            max_model_calls=100,
        )
        assert not summary["errors"]
        assert [
            (unit["unit_id"], attempt)
            for unit, attempt in kernel.submitted[before:]
            if unit["stage"] == "extract"
        ] == [(uid, 1)]


def test_extraction_seed_keeps_independent_task_after_absorbed_timeout(monkeypatch):
    def extract(model, question, **config):
        model({"part": "first", "question": question, "sources": []})
        if question == "affected":
            try:
                model({"part": "follow-up", "question": question, "sources": []})
            except grade_units.JudgeTransportError:
                pass
            model({"part": "later", "question": question, "sources": []})
        return []

    monkeypatch.setattr(grade, "extract_cell", extract)
    tasks = {
        key: {"question": key, "rendered": None} for key in ("affected", "neighbor")
    }
    checkpoint = {}
    expected = {}

    def record(digest, payload):
        part = payload["part"]
        reply = {
            "value": None,
            "raw": [],
            "error": "timed_out" if part == "follow-up" else None,
        }
        checkpoint[digest] = reply
        if part == "first":
            expected[digest] = reply
        return reply

    for key, task in tasks.items():
        grade_units._execute_task("extract", key, task, record, [])
    assert len(checkpoint) == 4
    assert grade_units._extraction_seed(tasks, checkpoint) == expected


def test_partial_extraction_defers_shared_page_until_replayable(tmp_path, monkeypatch):
    fake = FakeModel.__call__
    shared_url = "https://a.example/1"

    def extract_distinct_claims(self, payload):
        reply = fake(self, payload)
        if "sources" in payload:
            for claim, source in zip(reply["claims"], payload["sources"]):
                if source["url"] == shared_url:
                    claim["text"] = payload["question"] + " " + claim["text"]
        return reply

    monkeypatch.setattr(FakeModel, "__call__", extract_distinct_claims)
    with FixtureKernel(stop="first_deadline", stop_source=shared_url) as kernel:
        config = grade_units.GradeKernel(kernel, ROLES, 1, save_checkpoints=True)
        run, summary = run_fixture(tmp_path, config)
        assert f"Verification deferred for {shared_url} pending extraction" in summary[
            "errors"
        ]
        verify = run / "grading" / "verify" / f"{grade._page_key(shared_url)}.json"
        assert not verify.exists()
        kernel.stop = None
        _, summary = run_fixture(tmp_path, config, run=run)
        assert not summary["errors"]
        verdicts = read_json(verify)["verdicts"]
        assert any(text.startswith("How do") for text in verdicts)
        assert any(text.startswith("What changed") for text in verdicts)
    checkpoint = run / ".grade-units" / "grading" / "replay"
    replay_grade(
        tmp_path / "state",
        checkpoint,
        tmp_path / "replay",
        run.name,
        set_root=tmp_path,
        progress=None,
    )


def test_retry_after_deadline_replacement_has_unusable_reply(tmp_path):
    with FixtureKernel(stop="first_deadline") as server:
        config = partial(grade_units.GradeKernel, server, ROLES, 2)
        run, summary = run_fixture(tmp_path, config(call_timeout=1))
        assert any("deadline_exceeded" in error for error in summary["errors"])

        server.stop = "response_not_json"
        server.stopped_uid = None
        _, summary = run_fixture(tmp_path, config(call_timeout=2), run=run)
        uid = server.stopped_uid
        assert any(
            uid in error and "grading_reply_unusable" in error
            for error in summary["errors"]
        )

        server.stop = None
        before = len(server.submitted)
        _, summary = run_fixture(tmp_path, config(call_timeout=2), run=run)
        assert not summary["errors"]
        [(replacement, attempt)] = [
            (unit, attempt)
            for unit, attempt in server.submitted[before:]
            if unit["stage"] == "extract"
        ]
        assert replacement["unit_id"] != uid
        assert attempt is None
        receipts = read_json(run / "grading" / "units.json")
        assert receipts[uid]["reason"] == "grading_reply_unusable"


def test_resume_with_legacy_held_receipt(tmp_path):
    with FixtureKernel() as server:
        config = grade_units.GradeKernel(server, ROLES, 2, save_checkpoints=True)
        run, summary = run_fixture(tmp_path, config)
        assert not summary["errors"]
        path = run / "grading" / "units.json"
        receipts = read_json(path)
        receipts["prior-unit"] = {"status": "held", "role": "judge", "usage": []}
        write_json(path, receipts)
        lines = []
        next((run / "grading" / "extract").glob("*/*.json")).unlink()
        _, summary = run_fixture(tmp_path, config, run=run, progress=lines.append)
        assert not summary["errors"]
        assert any("held 1" in line for line in lines)


def test_replay_uses_final_sweep_value_unit(tmp_path, monkeypatch):
    capture_attempts = Counter()
    capture_url = "https://b.example/2"
    capture_with_retries = grade.capture_with_retries
    monkeypatch.setattr(
        grade, "capture_with_retries", partial(capture_with_retries, delays=())
    )

    def capture(url):
        capture_attempts[url] += 1
        if url == capture_url and capture_attempts[url] == 1:
            return {"status": "capture_failed", "reason": "fetch_timeout", "text": None}
        return PAGES[url]

    with FixtureKernel() as server:
        config = grade_units.GradeKernel(server, ROLES, 2, save_checkpoints=True)
        run, summary = run_fixture(tmp_path, config, capture=capture)
        assert not summary["errors"]
        assert summary["capture"]["swept_pages"] == 1
        value_units = [unit for unit, _ in server.submitted if unit["stage"] == "value"]
    checkpoint = run / ".grade-units" / "grading" / "replay"
    active = read_json(checkpoint.parent / "replay-units.json")["value"].values()
    superseded = [
        unit["unit_id"] for unit in value_units if unit["unit_id"] not in active
    ]
    assert superseded
    assert all(read_json(checkpoint / f"{uid}.json")["usage"] for uid in superseded)
    replay_grade(
        tmp_path / "state",
        checkpoint,
        tmp_path / "replay",
        run.name,
        set_root=tmp_path,
        progress=None,
    )


def test_zero_call_verify_and_value_finish_at_cap(tmp_path):
    def uncapturable(url):
        return {"status": "capture_failed", "reason": "http_404", "text": None}

    with FixtureKernel() as server:
        config = grade_units.GradeKernel(server, ROLES, 2)
        run, summary = run_fixture(tmp_path, config)
        assert not summary["errors"]
        cap = sum(
            len(server.replies.get(unit["unit_id"], ()))
            for unit, _ in server.submitted
            if unit["stage"] in {"extract", "cluster"}
        )
        before = len(server.submitted)
        _, summary = run_fixture(
            tmp_path,
            config,
            capture=uncapturable,
            max_model_calls=cap,
            run=clone_inputs(run, tmp_path / "uncapturable"),
        )
        assert not summary["errors"]
        assert summary["model_calls"] == cap
        assert {unit["stage"] for unit, _ in server.submitted[before:]} == {
            "extract",
            "cluster",
        }


def test_job_call_cap_and_cli_method_guard(tmp_path, monkeypatch, capsys):
    with FixtureKernel() as server:
        config = grade_units.GradeKernel(server, ROLES, 1)
        run, summary = run_fixture(tmp_path, config, max_model_calls=3)
        counts = Counter(unit["stage"] for unit, _ in server.submitted)
        assert counts["extract"] > 1
        assert sum(map(len, server.replies.values())) == summary["model_calls"] == 3
        assert any("max-model-calls" in error for error in summary["errors"])
        previous = len(server.submitted)
        changed = {**ROLES, "judge": WorkerClassRole(tuple(WORKERS), "fake-2")}
        with pytest.raises(grade.InsightError, match="model pin differs"):
            run_fixture(tmp_path, grade_units.GradeKernel(server, changed), run=run)
        assert len(server.submitted) == previous
    monkeypatch.setenv(cli.LIVE_ENV, "1")
    args = [
        "insight",
        "grade",
        "--run",
        str(run),
        "--kernel",
        "command",
        "--kernel-command",
        "unused",
        "--extractor-worker-class",
        "first",
        "--judge-worker-class",
        "second",
        "--allow-model-change",
        "judge",
    ]
    assert cli.main(args) == 2
    assert "--model-change-reason" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["grade", "regrade"])
@pytest.mark.parametrize("role", ["extractor", "judge"])
@pytest.mark.parametrize(
    "selector, value",
    [("--claude-broker-provider", "claude-code"), ("--claude-token-pool", "fixture")],
)
def test_local_cli_accepts_mixed_worker_class_and_legacy_roles(
    monkeypatch, command, role, selector, value
):
    legacy = "judge" if role == "extractor" else "extractor"
    for name in ("EXTRACTOR", "JUDGE"):
        monkeypatch.delenv(f"SEW_{name}_WORKER_CLASS", raising=False)
    monkeypatch.setattr("sew.worker_classes.worker_class_sdk", lambda: object())

    def check_dispatch(args):
        assert args.kernel == "local"
        assert args.worker_classes == {role: ("first",)}
        assert getattr(args, f"{legacy}_harness") == "claude-code"
        return 0

    monkeypatch.setattr(cli, "_insight_grade", check_dispatch)
    args = [
        "insight",
        command,
        "--run",
        "fixture",
        "--extraction",
        "extract-v2",
        f"--{role}-worker-class",
        "first",
        f"--{legacy}-model",
        "fake-1",
        "--harness-auth",
        "broker",
        selector,
        value,
    ]
    assert cli.main(args) == 0


def test_regrade_cli_submits_units_and_reuses_saved_pages(tmp_path, monkeypatch):
    run, summary = run_fixture(tmp_path)
    assert not summary["errors"]
    iset = grade.load_set(read_json(run / "manifest.json")["set_id"], tmp_path)
    monkeypatch.setattr(grade, "load_set", lambda *args: iset)
    monkeypatch.setattr(
        grade,
        "_default_capture",
        lambda *args: pytest.fail("regrade repeated a page fetch"),
    )
    monkeypatch.setattr(
        grade,
        "_preflight_models",
        lambda *args: pytest.fail("regrade probed local sign-in"),
    )
    monkeypatch.setenv(cli.LIVE_ENV, "1")
    previews = []

    def resolve_model(name, *, model=None):
        previews.append((name, model))
        return {"default_model": "fake-1", "harness": "codex"}

    def forbid_auth(*args, **kwargs):
        pytest.fail("regrade requested credentials or capacity on the caller")

    monkeypatch.setattr(
        "sew.worker_classes.worker_class_sdk",
        lambda: SimpleNamespace(
            resolve_worker_class=resolve_model,
            worker_class_chain=lambda name: [],
            worker_class_auth=forbid_auth,
            worker_class_capacity=forbid_auth,
        ),
    )
    with FixtureKernel() as kernel:
        monkeypatch.setattr(
            "sew.kernel.protocol.get_host",
            lambda: type("Host", (), {"kernel": lambda self: kernel})(),
        )
        args = [
            "insight",
            "regrade",
            "--run",
            str(run),
            "--kernel",
            "host",
            "--extraction",
            "extract-v2",
            "--out",
            "regraded",
            "--extractor-model",
            "fake-1",
            "--extractor-worker-class",
            "first",
            "--judge-worker-class",
            "second",
            "--unit-size",
            "2",
        ]
        assert cli.main(args) == 0
        assert kernel.submitted
        method = read_json(run / "regraded" / "grading.json")
        assert {row["harness"] for row in method["requests"].values()} == {"codex"}
        receipts = read_json(run / "regraded" / "units.json")
        assert len(receipts) == len(kernel.submitted)
        assert cli.main([*args, "--resume"]) == 0
        assert len(kernel.submitted) == len(receipts)
        assert previews == [("first", "fake-1"), ("second", None)]


def test_comparison_rejects_verdict_bytes_and_unexcluded_method_keys(tmp_path):
    before, after = tmp_path / "before", tmp_path / "after"
    for tree in (before, after):
        write_json(tree / "grading.json", {"seed": 7, "created_at": str(tree)})
        write_json(tree / "units.json", {"kernel": str(tree)})
        write_json(tree / "verify" / "page.json", {"verdicts": {"claim": 1}})
    compare_grading_trees(before, after)
    write_json(after / "grading.json", {"seed": 8, "created_at": "another time"})
    with pytest.raises(grade.InsightError, match="keys differ: seed"):
        compare_grading_trees(before, after)
    write_json(after / "grading.json", {"seed": 7})
    write_json(after / "verify" / "page.json", {"verdicts": {"claim": 0}})
    with pytest.raises(grade.InsightError, match="verify/page.json"):
        compare_grading_trees(before, after)


@pytest.mark.parametrize("followup_error", ["response_not_json", "timed_out"])
def test_kernel_extraction_keeps_first_reply_after_unusable_followup(
    tmp_path, followup_error
):
    unit = {
        "stage": "extract",
        "role": "extractor",
        "model": "fake-1",
        "allow_model_change": False,
        "budget": {"max_calls": 3, "max_tokens": 100, "deadline_seconds": 10},
    }
    replies = iter(
        [
            Reply({"claims": [{"text": "Uncited claim"}]}, 1, 1),
            Reply(None, 1, 1, error=followup_error),
            Reply(None, 1, 1, error=followup_error),
        ]
    )
    record = {
        "kind": "results",
        "items": [{"url": "https://example.test", "text": "Evidence"}],
    }
    inputs = {
        "call_timeout": 1,
        "tasks": {
            "cell": {
                "question": "Which evidence?",
                "record": record,
                "rendered": None,
            }
        },
    }
    code = grade_units.run_grading_tasks(
        unit,
        1,
        inputs,
        tmp_path,
        {},
        [],
        lambda *_: next(replies),
        started=0,
        clock=lambda: 0,
    )
    assert code == 0
    result = read_json(tmp_path / grade_units.OUTPUT)
    assert result["values"]["cell"]["claims"][0]["text"] == "Uncited claim"


def test_forgotten_retry_gets_fresh_call_budget_and_keeps_receipt(tmp_path):
    with FixtureKernel(stop="fail") as first:
        config = grade_units.GradeKernel(first, ROLES, 2)
        run, _ = run_fixture(tmp_path, config)
        uid = first.stopped_uid
        # Fail the terminal retry before it can commit another reply.
        first.stopped_uid = None
        run_fixture(tmp_path, config, run=run, max_model_calls=1)
        path = run / "grading" / "units.json"
        old = read_json(path)[uid]
        saved = read_json(
            run / ".grade-units" / "grading" / "plans" / "extract" / f"{uid}.json"
        )
        assert saved["baseline"] == len(old["usage"]) == 1
    with FixtureKernel() as second:
        config = grade_units.GradeKernel(second, ROLES, 2)
        _, summary = run_fixture(tmp_path, config, run=run, max_model_calls=1)
        assert summary["model_calls"] == 1
        [(new, retry)] = second.submitted
        assert retry is None and new["unit_id"] != uid
        assert new["budget"]["max_calls"] == 1
        assert read_json(path)[uid] == old


def test_blinding_failure_leaves_other_question_gradeable(tmp_path, monkeypatch):
    cluster = grade.cluster_claims
    failed = []

    def cluster_one(model, claims, **kwargs):
        if claims[0]["question_id"] == "Q1":
            failed.append("Q1")
            raise grade.BlindingError("fixture")
        return cluster(model, claims, **kwargs)

    monkeypatch.setattr(grade, "cluster_claims", cluster_one)
    with FixtureKernel() as kernel:
        config = grade_units.GradeKernel(kernel, ROLES, 1)
        run, summary = run_fixture(tmp_path, config)
        assert any("grading_blinding_error" in error for error in summary["errors"])
        assert (run / "grading" / "judge" / "Q2.json").exists()
        assert not (run / "grading" / "judge" / "Q1.json").exists()
        _, summary = run_fixture(tmp_path, config, run=run)
        assert any("grading_blinding_error" in error for error in summary["errors"])
    assert failed == ["Q1"]


def test_verify_blinding_failure_only_pins_offending_page(tmp_path, monkeypatch):
    verify = grade.verify_page
    offending_page, independent_page = list(PAGES)[:2]
    rejected = []

    def verify_one(model, page, texts, **kwargs):
        if "Stripe Minions" in page:
            rejected.append(page)
            raise grade.BlindingError("fixture")
        return verify(model, page, texts, **kwargs)

    monkeypatch.setattr(grade, "verify_page", verify_one)
    with FixtureKernel() as kernel:
        config = grade_units.GradeKernel(kernel, ROLES, 4)
        run, summary = run_fixture(tmp_path, config)
        assert len(summary["errors"]) == 1
        assert offending_page in summary["errors"][0]
        out = run / "grading" / "verify"
        assert (out / f"{grade._page_key(independent_page)}.json").is_file()
        assert not (out / f"{grade._page_key(offending_page)}.json").exists()
        _, summary = run_fixture(tmp_path, config, run=run)
        assert len(summary["errors"]) == 1
        assert offending_page in summary["errors"][0]
    assert len(rejected) == 1


def test_kernel_extract_v1_limits_malformed_reply_to_two_calls(tmp_path):
    with FixtureKernel(stop='response_not_json') as kernel:
        _, summary = run_fixture(tmp_path, grade_units.GradeKernel(kernel, ROLES, 2),
                                 extraction_version=grade.EXTRACT_V1)
        assert any('grading_reply_unusable' in error for error in summary['errors'])
        assert len(kernel.replies[kernel.stopped_uid]) == 2


def test_best_deadline_seed_uses_generation_above_missing_replacement(tmp_path, monkeypatch):
    class ReplacementDeadline(FixtureKernel):
        def fake_model(self, unit, cancelled):
            if getattr(self, 'fail_replacement', False) and unit['stage'] == 'extract':
                self.replacement = unit['unit_id']
                def stop(*args):
                    raise RunnerStop('failed', 'deadline_exceeded')
                return stop
            return super().fake_model(unit, cancelled)

    with ReplacementDeadline(stop='deadline') as kernel:
        config = partial(grade_units.GradeKernel, kernel, ROLES, 2)
        run, summary = run_fixture(tmp_path, config(call_timeout=1), extract_mode='per-result')
        assert any('deadline_exceeded' in error for error in summary['errors'])
        kernel.stop = None
        kernel.fail_replacement = True
        _, summary = run_fixture(tmp_path, config(call_timeout=2), run=run, extract_mode='per-result')
        assert any(kernel.replacement in error for error in summary['errors'])
        kernel.fail_replacement = False
        original_collect = kernel.collect

        def collect(app, uid, out):
            if uid == kernel.replacement:
                raise KernelError('result_unavailable', 'Missing replacement result')
            return original_collect(app, uid, out)

        monkeypatch.setattr(kernel, 'collect', collect)
        _, summary = run_fixture(tmp_path, config(call_timeout=2), run=run, extract_mode='per-result')
        assert not summary['errors']
        plans = run / '.grade-units' / 'grading' / 'plans' / 'extract'
        assert any(read_json(file).get('retry_generation') == 2 for file in plans.glob('*.json'))
