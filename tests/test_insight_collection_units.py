"""Collection through a fake kernel with offline native harness and writer replies."""

import importlib
import shlex
from dataclasses import replace
from datetime import UTC, date, datetime
from functools import partial
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from uuid import UUID

import pytest

from sew import cli, live_harness
from sew.insight import collection_units
from sew.insight.catalog import InsightError, load_profiles, load_shared
from sew.insight.run import cell_path, plan_run, read_json
from sew.kernel import HostKernel, KernelError, LocalKernel, run_units
from sew.kernel.runner import Reply, RunnerStop
from test_insight_native import SET_ID, _resolver
from test_insight_queries import WRITTEN
from test_work_unit import awaited, command_fixture

collection = importlib.import_module("sew.insight.run")
CLAUDE = "claude-native.search"
CODEX = "codex-native.search"
EXTRACTOR = "fixture-extractor"
CLASSES = {"claude-code": ("first",), "codex": ("second",), "extractor": ("third",)}


class FixtureKernel(LocalKernel):
    def __init__(self, writer=None):
        self.clock = 0
        self.submitted = []
        self.writer = writer
        super().__init__(
            model_factory=lambda unit, cancelled: self.writer,
            worker_models={
                "first": {load_profiles([CLAUDE])[CLAUDE].params["model"]},
                "second": {load_profiles([CODEX])[CODEX].params["model"]},
                "third": {EXTRACTOR},
                "replacement": {EXTRACTOR},
            },
            max_inflight=1,
            wall_clock=lambda: self.clock,
        )

    def submit(self, unit, bundle_dir, retry_after_attempt=None):
        self.submitted.append((unit, retry_after_attempt))
        return super().submit(unit, bundle_dir, retry_after_attempt)


def _config(kernel, classes=CLASSES):
    return collection_units.CollectionKernel(
        HostKernel(SimpleNamespace(kernel=lambda: kernel)), classes, "claude-code"
    )


def _plan(tmp_path, arm=CLAUDE, **options):
    return plan_run(
        SET_ID,
        arms=[arm],
        question_ids=options.pop("question_ids", ["Q01"]),
        state_root=tmp_path,
        **options,
    )


@pytest.fixture(autouse=True)
def _fast_poll(monkeypatch):
    monkeypatch.setattr(
        collection_units, "run_units", partial(run_units, poll_seconds=0.015)
    )


def _spawn(
    monkeypatch,
    harness,
    *,
    usd=0.22,
    first_hold=False,
    subscription=False,
    token_limit=None,
):
    calls = []
    monkeypatch.setenv("SEW_HARNESS_LIVE", "1")
    monkeypatch.setenv("WORK_UNIT_HARNESS", harness)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture-only")
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-only")
    if subscription:
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "fixture-oauth")
    monkeypatch.setattr(collection, "now", lambda: "2026-12-22T00:00:00+00:00")
    monkeypatch.setattr(collection, "uuid4", lambda: UUID(int=1))
    executor = partial(collection.execute_cell, clock=lambda: 1)
    monkeypatch.setattr(collection, "execute_cell", executor)
    monkeypatch.setattr(collection_units, "execute_cell", executor)

    def spawn(argv, *, prompt, cwd, env, protocol, limits, **_):
        assert protocol.harness_id == harness
        assert Path(env["HOME"]) == cwd
        if token_limit is not None:
            assert limits.max_total_tokens == token_limit
        if protocol.harness_id == "codex":
            model = argv[argv.index("--model") + 1]
            calls.append((prompt, model))
            if subscription:
                assert "CODEX_API_KEY" not in env and "OPENAI_API_KEY" not in env
                home = Path(env["CODEX_HOME"])
                assert home.is_relative_to(cwd)
                assert read_json(home / "auth.json")["tokens"] == {
                    "access_token": "fixture-oauth"
                }
            else:
                assert env["CODEX_API_KEY"] == "fixture-only"
            assert (
                'web_search = "live"'
                in (Path(env["CODEX_HOME"]) / "config.toml").read_text()
            )
            events = [
                {"type": "thread.started", "model": model},
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": "Synthetic result."},
                },
                {
                    "type": "turn.completed",
                    "usage": {"input_tokens": 100, "output_tokens": 10},
                },
            ]
        else:
            model = argv[argv.index("--model") + 1]
            calls.append((prompt, model))
            if subscription:
                assert env["ANTHROPIC_AUTH_TOKEN"] == "fixture-oauth"
                assert "ANTHROPIC_API_KEY" not in env
            else:
                assert env["ANTHROPIC_API_KEY"] == "fixture-only"
            assert argv[argv.index("--tools") + 1] == "WebSearch,WebFetch"
            events = [
                {
                    "type": "result",
                    "subtype": "success",
                    "result": "Synthetic result.",
                    "num_turns": 1,
                    "total_cost_usd": usd,
                    "usage": {"input_tokens": 100, "output_tokens": 10},
                    "modelUsage": {model: {}},
                }
            ]
        if first_hold and len(calls) == 1:
            return live_harness.ProcessOutcome(
                stderr_tail="usage limit reached", exit_code=1
            )
        return live_harness.ProcessOutcome(
            events=[{"event": event} for event in events], exit_code=0
        )

    monkeypatch.setattr(live_harness, "spawn_and_capture", spawn)
    return calls


@pytest.mark.parametrize(
    ("arm", "harness"), [(CLAUDE, "claude-code"), (CODEX, "codex")]
)
def test_native_command_cell_matches_local_bytes(tmp_path, monkeypatch, arm, harness):
    resolve_limits = live_harness.resolve_live_limits
    monkeypatch.setattr(
        live_harness,
        "resolve_live_limits",
        lambda config: replace(resolve_limits(config), max_total_tokens=500),
    )
    calls = _spawn(monkeypatch, harness, token_limit=500)
    local = _plan(tmp_path / "local", arm)
    collection.run(
        local,
        resolver=_resolver(
            SEW_ANTHROPIC_API_KEY="fixture-only", SEW_OPENAI_API_KEY="fixture-only"
        ),
        progress=None,
    )
    remote = _plan(tmp_path / "remote", arm)
    with FixtureKernel() as kernel, command_fixture(tmp_path, kernel) as (prefix, _):
        assert (
            cli.main(
                [
                    "insight",
                    "run",
                    "--set",
                    SET_ID,
                    "--state-root",
                    str(tmp_path / "remote"),
                    "--arms",
                    arm,
                    "--questions",
                    "Q01",
                    "--kernel",
                    "command",
                    "--kernel-command",
                    shlex.join(prefix),
                    f"--{harness}-worker-class",
                    CLASSES[harness][0],
                ]
            )
            == 0
        )
        [(unit, retry)] = kernel.submitted
        assert (unit["stage"], unit["role"], unit["model"], retry) == (
            "native-cell",
            harness,
            calls[0][1],
            None,
        )
    for path in ("ledger.json", f"cells/Q01/{arm}.json"):
        assert (Path(remote["run_dir"]) / path).read_bytes() == (
            Path(local["run_dir"]) / path
        ).read_bytes()
    assert calls[0] == calls[1]


@pytest.mark.parametrize("cap", ["run", "arm", "cell"])
def test_native_units_obey_existing_spend_caps(tmp_path, monkeypatch, cap):
    calls = _spawn(monkeypatch, "claude-code", usd=2.50)
    plan = _plan(
        tmp_path,
        question_ids=["Q01", "Q02", "Q03"],
        max_usd=6 if cap == "run" else 20,
        arm_max_usd=6 if cap == "arm" else None,
    )
    if cap == "cell":
        plan["profiles"][CLAUDE] = replace(
            plan["profiles"][CLAUDE], max_usd_per_question=1
        )
    with FixtureKernel() as kernel:
        result = collection.run(plan, progress=None, collection_kernel=_config(kernel))
        assert len(kernel.submitted) == len(calls) == (0 if cap == "cell" else 2)
    expected = {"skipped_cap": 3} if cap == "cell" else {"ok": 2, "skipped_cap": 1}
    assert result["status_counts"] == expected
    path = Path(plan["run_dir"]) / "ledger.json"
    if cap == "cell":
        assert not path.exists()
        return
    ledger = read_json(path)
    assert ledger.get("reserved", {}) == {} and "pending" not in ledger
    assert sum(ledger["spent"].values()) == 5


@pytest.mark.parametrize("overnight", [False, True])
def test_native_runtime_hold_leaves_no_cell_and_resume_settles_once(
    tmp_path, monkeypatch, overnight
):
    calls = _spawn(monkeypatch, "claude-code", first_hold=True)

    def plan_for(day):
        if not overnight:
            return _plan(tmp_path)
        return plan_run(
            SET_ID,
            arms=[CLAUDE, "brave.search"],
            question_ids=["Q01", "Q02"],
            state_root=tmp_path,
            run_id="overnight",
            baseline_profile_dir=Path(__file__).resolve().parents[1]
            / "config/insight/profiles@2026-11",
            today=date(2026, 12, day),
        )

    plan = plan_for(22)
    run_dir = Path(plan["run_dir"])

    def interrupt_on_hold(line):
        if " held (provider_quota_exhausted)" in line:
            raise KeyboardInterrupt

    with FixtureKernel() as kernel:
        options = {"collection_kernel": _config(kernel)}
        with pytest.raises(KeyboardInterrupt):
            collection.run(plan, progress=interrupt_on_hold, **options)
        [(unit, _)] = kernel.submitted
        assert not cell_path(run_dir, "Q01", CLAUDE).exists()
        held = kernel.collect("searchlight", unit["unit_id"], tmp_path / "held")
        assert held["reason"] == "provider_quota_exhausted"
        assert held["outputs"] == [] and held["usage"] == []
        assert read_json(run_dir / "ledger.json")["reserved"] == {CLAUDE: 2.0}
        if overnight:

            class NextDay(datetime):
                @classmethod
                def now(cls, tz=None):
                    return cls(2026, 12, 23, tzinfo=tz)

            monkeypatch.setattr(collection, "datetime", NextDay)
        kernel.clock = 60
        kernel._wake.set()
        resumed_plan = plan_for(23)
        result = collection.run(resumed_plan, progress=None, **options)
        assert len(kernel.submitted) == 1
    assert result["status_counts"] == {"ok": 1} and len(calls) == 2
    if overnight:
        assert result["stopped"] == {
            "reason": "study_day_ended",
            "remaining_cells": sum(not cell["done"] for cell in resumed_plan["cells"])
            - 1,
        }
    ledger = read_json(run_dir / "ledger.json")
    assert ledger["spent"][CLAUDE] == 0.22
    assert sum(ledger["spent"].values()) == 0.22
    assert ledger["reserved"] == {} and "pending" not in ledger
    receipt = read_json(cell_path(run_dir, "Q01", CLAUDE))
    assert "unit_id" not in receipt
    if overnight:
        assert receipt["date"] == "2026-12-23"
        assert read_json(run_dir / "manifest.json")["run_date"] == "2026-12-22"


@pytest.mark.parametrize(
    ("auth", "outcome", "status", "first_cost"),
    [
        ("api-key", {"timed_out": True}, "timeout", 2.0),
        ("api-key", {"spawn_error": "missing"}, "unavailable", 0.0),
        ("broker", {"spawn_error": "missing"}, "unavailable", 0.0),
    ],
)
def test_resume_recollects_settled_incomplete_cell(
    tmp_path, monkeypatch, auth, outcome, status, first_cost
):
    calls = _spawn(monkeypatch, "claude-code", subscription=auth == "broker")
    spawn = live_harness.spawn_and_capture

    def incomplete_once(*args, **kwargs):
        normal = spawn(*args, **kwargs)
        if len(calls) == 1:
            return live_harness.ProcessOutcome(exit_code=1, **outcome)
        return normal

    def disconnect(line):
        if line.endswith(" succeeded"):
            raise KeyboardInterrupt

    monkeypatch.setattr(live_harness, "spawn_and_capture", incomplete_once)
    plan = _plan(tmp_path, harness_auth=auth)
    with FixtureKernel() as kernel:
        options = {"collection_kernel": _config(kernel)}
        with pytest.raises(KeyboardInterrupt):
            collection.run(plan, progress=disconnect, **options)
        first = collection.run(plan, progress=None, **options)
        assert first["status_counts"] == {status: 1}
        assert first["spent_usd_total"] == first_cost
        assert len(kernel.submitted) == len(calls) == 1
        resumed = collection.run(
            _plan(tmp_path, harness_auth=auth), progress=None, **options
        )
        assert resumed["status_counts"] == {"ok": 1}
        second_cost = 0.22 if auth == "api-key" else 0
        assert resumed["spent_usd_total"] == first_cost + second_cost
        assert len({unit["unit_id"] for unit, _ in kernel.submitted}) == len(calls) == 2


@pytest.mark.parametrize(("arm", "harness"), [(CLAUDE, "claude-code"), (CODEX, "codex")])
def test_billed_quota_error_settles_without_retry(tmp_path, monkeypatch, arm, harness):
    calls = _spawn(monkeypatch, harness, usd=0.75)
    spawn = live_harness.spawn_and_capture

    def quota(*args, **kwargs):
        normal = spawn(*args, **kwargs)
        if arm == CODEX:
            events = [
                normal.events[0],
                {"event": {"type": "item.completed", "item": {"type": "web_search"}}},
                {"event": {"type": "turn.failed", "error": {"message": "429 Too Many Requests"}}},
            ]
            return replace(normal, events=events, exit_code=1)
        event = normal.events[-1]["event"]
        del event["usage"], event["num_turns"]
        event.update(is_error=True, api_error_status=429)
        return replace(normal, exit_code=1)

    monkeypatch.setattr(live_harness, "spawn_and_capture", quota)
    with FixtureKernel() as kernel:
        options = {"progress": None, "collection_kernel": _config(kernel)}
        plan = _plan(tmp_path, arm)
        result = collection.run(plan, **options)
        assert result["status_counts"] == {"failed": 1}
        spent = result["spent_usd_total"]
        if arm == CODEX:
            receipt = read_json(cell_path(Path(plan["run_dir"]), "Q01", arm))
            assert receipt["tool_counts"]["searches"] == 1
            assert receipt["cost"]["search_proxy_usd"] > 0
            assert spent == receipt["cost"]["usd"] > 0
        else:
            assert spent == 0.75
        assert collection.run(_plan(tmp_path, arm), **options)["spent_usd_total"] == spent
        assert len(kernel.submitted) == len(calls) == 1


def test_unknown_acknowledged_metered_unit_reconciles(tmp_path, monkeypatch):
    calls = _spawn(monkeypatch, "claude-code", first_hold=True)
    plan = _plan(tmp_path)
    run_dir = Path(plan["run_dir"])

    def disconnect(line):
        if " held (provider_quota_exhausted)" in line:
            raise KeyboardInterrupt

    with FixtureKernel() as kernel:
        with pytest.raises(KeyboardInterrupt):
            collection.run(plan, progress=disconnect, collection_kernel=_config(kernel))
        pending = read_json(run_dir / "ledger.json")["pending"]
        assert pending["submitted"] is True
    with FixtureKernel() as fresh:
        result = collection.run(
            _plan(tmp_path), progress=None, collection_kernel=_config(fresh)
        )
        assert result["stopped"]["reason"] == "unreconciled_submission"
        assert len(calls) == 1 and not fresh.submitted
        unreconciled = read_json(run_dir / "ledger.json")["unreconciled"]
        assert unreconciled["unit_id"] == pending["unit_id"]


def test_unadmitted_reservation_uses_current_code_ref(tmp_path, monkeypatch):
    calls = _spawn(monkeypatch, "claude-code")
    plan = _plan(tmp_path)
    run_dir = Path(plan["run_dir"])
    current_code_ref = collection_units.code_ref()

    def interrupt_before_admission(*args, **kwargs):
        raise KeyboardInterrupt

    with FixtureKernel() as kernel:
        options = {"progress": None, "collection_kernel": _config(kernel)}
        with monkeypatch.context() as patch:
            patch.setattr(collection_units, "code_ref", lambda: "0" * 40)
            patch.setattr(kernel, "submit", interrupt_before_admission)
            with pytest.raises(KeyboardInterrupt):
                collection.run(plan, **options)
        pending = read_json(run_dir / "ledger.json")["pending"]
        assert pending["submitted"] is False
        result = collection.run(_plan(tmp_path), **options)
        [(new_unit, _)] = kernel.submitted
        assert new_unit["unit_id"] != pending["unit_id"]
        assert new_unit["code_ref"] == current_code_ref
        assert len(calls) == 1 and result["spent_usd_total"] == 0.22


def test_kernel_followup_uses_extractor_worker(monkeypatch):
    worker = object()
    kernel = object()
    args = SimpleNamespace(
        extractor_model=EXTRACTOR,
        extractor_harness="claude-code",
        claude_broker_provider=None,
    )

    def bind(actual_args, role, model, **_):
        assert actual_args is args and role == "extractor" and model == EXTRACTOR
        return worker

    def execute(_plan, *, writer, collection_kernel, **_):
        assert collection_kernel is kernel
        assert writer() is worker
        return "used worker"

    monkeypatch.setattr(cli, "_single_worker_transport", bind)
    monkeypatch.setattr(collection, "_execute_plan", execute)
    assert cli._insight_run_locked(
        args, {"followup_cells": 1}, collection_kernel=kernel
    ) == "used worker"


@pytest.mark.parametrize(("arm", "harness"), [(CLAUDE, "claude-code"), (CODEX, "codex")])
def test_subscription_unit_uses_only_provisioned_access(
    tmp_path, monkeypatch, arm, harness
):
    calls = _spawn(monkeypatch, harness, subscription=True)
    if harness == "codex":
        home = tmp_path / "provisioned"
        home.mkdir()
        collection.write_json(
            home / "auth.json", {"tokens": {"access_token": "fixture-oauth"}}
        )
        monkeypatch.setenv("CODEX_HOME", str(home))
    plan = _plan(tmp_path, arm, harness_auth="broker")
    with FixtureKernel() as kernel:
        result = collection.run(plan, progress=None, collection_kernel=_config(kernel))
    assert result["status_counts"] == {"ok": 1} and len(calls) == 1
    assert result["spent_usd_total"] == 0
    record = read_json(cell_path(Path(plan["run_dir"]), "Q01", arm))
    assert record["auth"] == record["cost"]["basis"] == "subscription"
    assert "fixture-oauth" not in str(record)


@pytest.mark.parametrize("document", ["null", "[]"])
def test_malformed_codex_login_holds_for_sign_in(tmp_path, monkeypatch, document):
    from sew.insight.native import _unit_credentials

    monkeypatch.setenv("WORK_UNIT_HARNESS", "codex")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    (tmp_path / "auth.json").write_text(document)
    with pytest.raises(RunnerStop) as stopped:
        _unit_credentials("codex", "broker")
    assert (stopped.value.status, stopped.value.reason) == ("held", "sign_in_required")


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_resume_terminal_metered_unit_does_not_retry(tmp_path, monkeypatch, status):
    from sew.insight import native

    calls = _spawn(monkeypatch, "claude-code")
    plan = _plan(tmp_path)
    run_dir = Path(plan["run_dir"])
    outcome_pending, release = Event(), Event()

    def fail(*_, **_options):
        outcome_pending.set()
        assert release.wait(5)
        raise RunnerStop("failed", "deadline_exceeded")

    def disconnect(line):
        if line.endswith(" running"):
            assert outcome_pending.wait(5)
            raise KeyboardInterrupt

    monkeypatch.setattr(native, "_check_unit_outcome", fail)
    with FixtureKernel() as kernel:
        options = {"collection_kernel": _config(kernel)}
        try:
            with pytest.raises(KeyboardInterrupt):
                collection.run(plan, progress=disconnect, **options)
            [(unit, _)] = kernel.submitted
            pending = read_json(run_dir / "ledger.json")["pending"]
            assert pending["unit_id"] == unit["unit_id"]
            if status == "cancelled":
                kernel.cancel(unit["app"], unit["unit_id"])
        finally:
            release.set()
        awaited(kernel, unit, status)
        result = collection.run(_plan(tmp_path), progress=None, **options)
        assert len(kernel.submitted) == len(calls) == 1
    ledger = read_json(run_dir / "ledger.json")
    assert "pending" not in ledger
    assert ledger["unreconciled"]["unit_id"] == unit["unit_id"]
    assert result["stopped"]["reason"] == "unreconciled_submission"
    assert result["spent_usd_total"] == 2.0
    assert not cell_path(run_dir, "Q01", CLAUDE).exists()


def test_failed_metered_unit_reconciles_without_a_cell(tmp_path, monkeypatch):
    from sew.insight import native
    from sew.insight.report import score

    calls = _spawn(monkeypatch, "claude-code")
    plan = _plan(tmp_path)
    run_dir = Path(plan["run_dir"])

    def fail(*_, **_options):
        raise RunnerStop("failed", "deadline_exceeded")

    monkeypatch.setattr(native, "_check_unit_outcome", fail)
    with FixtureKernel() as kernel:
        options = {"progress": None, "collection_kernel": _config(kernel)}
        result = collection.run(plan, **options)
        assert result["stopped"]["reason"] == "unreconciled_submission"
        assert result["spent_usd_total"] == 2.0 and len(calls) == 1
        assert not cell_path(run_dir, "Q01", CLAUDE).exists()
        collection.reconcile_submission(run_dir, f"Q01/{CLAUDE}", 0.22)
        resumed = collection.run(_plan(tmp_path), **options)
        assert resumed["spent_usd_total"] == 0.22 and len(kernel.submitted) == 1
    collection.write_json(run_dir / "grading" / "grading.json", {"seed": 1})
    report = score(run_dir)
    assert report["metrics"][CLAUDE]["cost_usd"]["value"] == 0.22
    [arm] = report["arms"]
    assert arm["counts"]["questions_attempted"] == 1


@pytest.mark.parametrize(
    ("arm", "auth"),
    [
        ("grok-native.search", "account"),
        ("claude-native.research", "api-key"),
        ("openai-responses.research", "api-key"),
        (CLAUDE, "account"),
        (CODEX, "account"),
    ],
)
def test_api_and_home_login_arms_stay_in_process(tmp_path, monkeypatch, arm, auth):
    plan = _plan(tmp_path, arm, harness_auth=auth)
    sent = []

    def local(profile, question, **options):
        sent.append((profile.arm_id, options["harness_auth"]))
        return {
            "arm_id": profile.arm_id,
            "question_id": question["id"],
            "status": "ok",
            "cost": {"usd": 0.01},
        }

    monkeypatch.setattr(collection, "execute_cell", local)
    with FixtureKernel() as kernel:
        summary = collection.run(plan, progress=None, collection_kernel=_config(kernel))
        assert not kernel.submitted
    assert sent == [(arm, auth)]
    assert summary["status_counts"] == {"ok": 1}


def _writer_profiles(profiles):
    profiles.mkdir()
    doc = load_profiles([CLAUDE])[CLAUDE].raw
    doc["params"]["brief"] = "{{OBJECTIVE}}"
    collection.write_json(profiles / f"{CLAUDE}.json", doc)
    collection.write_json(profiles / "_shared.json", load_shared().raw)
    return profiles


def test_kernel_query_writer_requires_extractor_model(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("SEW_HARNESS_LIVE", "1")
    profiles = _writer_profiles(tmp_path / "profiles")
    with FixtureKernel() as kernel, command_fixture(tmp_path, kernel) as (prefix, _):
        result = cli.main(
            [
                "insight",
                "run",
                "--set", SET_ID,
                "--state-root", str(tmp_path),
                "--profile-dir", str(profiles),
                "--arms", CLAUDE,
                "--questions", "Q01",
                "--kernel", "command",
                "--kernel-command", shlex.join(prefix),
                "--extractor-worker-class", CLASSES["extractor"][0],
                "--claude-code-worker-class", CLASSES["claude-code"][0],
            ]
        )
        assert not kernel.submitted
    assert result == 2
    assert "Kernel collection requires --extractor-model" in capsys.readouterr().err


def test_query_writer_cap_counts_checkpoints_once_across_questions(
    tmp_path, monkeypatch
):
    calls = _spawn(monkeypatch, "claude-code")
    profiles = _writer_profiles(tmp_path / "profiles")
    prompts = []

    def writer(payload, _tokens, _seconds):
        prompts.append(payload["instructions"])
        return Reply({} if len(prompts) == 2 else WRITTEN, 10, 4)

    def plan(limit):
        return _plan(
            tmp_path,
            question_ids=["Q01", "Q02"],
            max_model_calls=limit,
            profile_dir=profiles,
            extractor_model=EXTRACTOR,
        )

    run_dir = Path(plan(2)["run_dir"])
    with FixtureKernel(writer=writer) as kernel:
        options = {"progress": None, "collection_kernel": _config(kernel)}
        with pytest.raises(InsightError, match="reached --max-model-calls"):
            collection.run(plan(2), **options)
        assert not (run_dir / "cells").exists() and not calls
        assert read_json(run_dir / "model-calls.json")["calls"] == 2
        updated_classes = {**CLASSES, "extractor": ("replacement",)}
        result = collection.run(
            plan(3), progress=None, collection_kernel=_config(kernel, updated_classes)
        )
        first, second, retry, *native = kernel.submitted
        assert first[0]["stage"] == second[0]["stage"] == "query-writer"
        assert retry[0]["unit_id"] == second[0]["unit_id"] and retry[1] == 1
        assert retry[0]["worker_classes"] == ["replacement"]
        assert [item["stage"] for item, _ in native] == ["native-cell", "native-cell"]
        assert "Correct these violations" in prompts[2]
    assert len(prompts) == result["model_calls_used"] == 3
    assert len(calls) == 2
    assert (
        read_json(run_dir / "query-writer" / "Q02.json")["objective"]
        == WRITTEN["objective"]
    )


def test_handled_invalid_writer_reply_allows_new_unit(tmp_path, monkeypatch):
    _spawn(monkeypatch, "claude-code")
    profiles = _writer_profiles(tmp_path / "profiles")
    variant = f"{CLAUDE}.fixture"
    doc = read_json(profiles / f"{CLAUDE}.json")
    doc["variant"] = "fixture"
    collection.write_json(profiles / f"{variant}.json", doc)
    attempts = []

    def writer(payload, _tokens, _seconds):
        attempts.append(payload)
        return Reply({} if len(attempts) <= 2 else WRITTEN, 10, 4)

    def plan(arm, limit):
        return _plan(
            tmp_path,
            arm,
            profile_dir=profiles,
            extractor_model=EXTRACTOR,
            max_model_calls=limit,
        )

    with FixtureKernel(writer=writer) as kernel:
        options = {"progress": None, "collection_kernel": _config(kernel)}
        assert collection.run(plan(CLAUDE, 2), **options)["model_calls_used"] == 2
        assert collection.run(plan(variant, 3), **options)["model_calls_used"] == 3
        first, second = [
            unit for unit, _ in kernel.submitted if unit["stage"] == "query-writer"
        ]
        assert first["unit_id"] != second["unit_id"]
    assert len(attempts) == 3


def test_zero_cost_claude_refusal_holds_without_settlement(tmp_path, monkeypatch):
    _spawn(monkeypatch, "claude-code", usd=0)
    spawn = live_harness.spawn_and_capture

    def quota(*args, **kwargs):
        normal = spawn(*args, **kwargs)
        event = normal.events[-1]["event"]
        event.update(is_error=True, api_error_status=429)
        event["usage"] = dict.fromkeys(event["usage"], 0)
        return replace(normal, exit_code=1)

    def interrupt(line):
        if " held (provider_quota_exhausted)" in line:
            raise KeyboardInterrupt

    monkeypatch.setattr(live_harness, "spawn_and_capture", quota)
    plan = _plan(tmp_path)
    with FixtureKernel() as kernel, pytest.raises(KeyboardInterrupt):
        collection.run(plan, progress=interrupt, collection_kernel=_config(kernel))
    run_dir = Path(plan["run_dir"])
    assert not cell_path(run_dir, "Q01", CLAUDE).exists()
    assert read_json(run_dir / "ledger.json")["reserved"] == {CLAUDE: 2.0}


@pytest.mark.parametrize(
    "stage,missing_result",
    [
        ("query-writer", False),
        ("query-writer", True),
        ("native-cell", False),
        ("native-cell", True),
    ],
)
def test_terminal_collection_retries_use_current_checkout(
    tmp_path, monkeypatch, stage, missing_result
):
    calls = _spawn(monkeypatch, "claude-code", subscription=True)
    old_execute = collection_units.execute_cell
    failing = True

    def cell(*args, **kwargs):
        if failing and stage == "native-cell":
            raise RunnerStop("failed", "provider_unavailable")
        return old_execute(*args, **kwargs)

    def writer(*args):
        if failing:
            raise RunnerStop("failed", "provider_unavailable")
        return Reply(WRITTEN, 10, 4)

    def disconnect(line):
        if line.endswith(" failed"):
            raise KeyboardInterrupt

    monkeypatch.setattr(collection_units, "execute_cell", cell)
    plan_options = {"harness_auth": "broker"}
    if stage == "query-writer":
        plan_options.update(
            profile_dir=_writer_profiles(tmp_path / "profiles"),
            extractor_model=EXTRACTOR,
        )
    plan = _plan(tmp_path, **plan_options)
    run_dir = Path(plan["run_dir"])
    with FixtureKernel(writer=writer) as kernel:
        with pytest.raises(KeyboardInterrupt):
            collection.run(plan, progress=disconnect, collection_kernel=_config(kernel))
        [(old, _)] = kernel.submitted
        assert old["stage"] == stage
        original_collect = kernel.collect

        def collect(app, unit_id, out_dir):
            if missing_result and unit_id == old["unit_id"]:
                raise KernelError("result_unavailable", "Fixture lost the result")
            return original_collect(app, unit_id, out_dir)

        monkeypatch.setattr(kernel, "collect", collect)
        failing = False
        new_ref = "9" * 40
        monkeypatch.setattr(collection_units, "code_ref", lambda: new_ref)
        monkeypatch.setattr("sew.kernel.runner.code_ref", lambda: new_ref)
        monkeypatch.setattr(kernel, "_ref", new_ref)
        result = collection.run(
            _plan(tmp_path, **plan_options),
            progress=None,
            collection_kernel=_config(kernel),
        )
        new, retry = kernel.submitted[1]
        assert new["stage"] == stage and new["code_ref"] == new_ref
        assert new["unit_id"] != old["unit_id"] and retry is None
    if stage == "query-writer":
        saved = read_json(run_dir / "model-calls.json")
        assert saved["collection_units"][old["unit_id"]]["unconfirmed"] == [1]
    else:
        retired = read_json(
            run_dir / ".collection-units" / f"retired-{old['unit_id']}.json"
        )
        assert retired == {
            "attempt": 1,
            "status": "failed",
            "usage": None if missing_result else [],
        }
    assert result["status_counts"] == {"ok": 1} and len(calls) == 1


def test_permanent_subscription_failure_records_cell_and_continues(
    tmp_path, monkeypatch
):
    calls = _spawn(monkeypatch, "claude-code", subscription=True)
    execute = collection_units.execute_cell

    def cell(profile, question, **kwargs):
        if question["id"] == "Q01":
            raise RunnerStop("failed", "model_pin_mismatch")
        return execute(profile, question, **kwargs)

    monkeypatch.setattr(collection_units, "execute_cell", cell)
    options = {"question_ids": ["Q01", "Q02"], "harness_auth": "broker"}
    plan = _plan(tmp_path, **options)
    with FixtureKernel() as kernel:
        config = {"progress": None, "collection_kernel": _config(kernel)}
        result = collection.run(plan, **config)
        assert result["status_counts"] == {"failed": 1, "ok": 1}
        record = read_json(cell_path(Path(plan["run_dir"]), "Q01", CLAUDE))
        assert record["error_class"] == "model_pin_mismatch"
        assert record["attempted"] is True
        assert record["date"] == datetime.now(UTC).date().isoformat()
        assert record["unit_usage"] == []
        collection.run(_plan(tmp_path, **options), **config)
        assert len(kernel.submitted) == 2 and len(calls) == 1
