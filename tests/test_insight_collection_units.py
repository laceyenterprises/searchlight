"""Collection through a fake kernel with offline native harness and writer replies."""

import importlib
import shlex
from functools import partial
from pathlib import Path
from uuid import UUID

import pytest

from sew import cli, live_harness
from sew.insight import collection_units
from sew.insight.catalog import InsightError, load_profiles, load_shared
from sew.insight.run import cell_path, plan_run, read_json
from sew.kernel import HostKernel, LocalKernel, run_units
from sew.kernel.runner import Reply, RunnerStop
from test_insight_native import SET_ID, _resolver
from test_insight_queries import WRITTEN
from test_work_unit import command_fixture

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
            },
            max_inflight=1,
            wall_clock=lambda: self.clock,
        )

    def submit(self, unit, bundle_dir, retry_after_attempt=None):
        self.submitted.append((unit, retry_after_attempt))
        return super().submit(unit, bundle_dir, retry_after_attempt)


def _config(kernel):
    from types import SimpleNamespace

    return collection_units.CollectionKernel(
        HostKernel(SimpleNamespace(kernel=lambda: kernel)), CLASSES, "claude-code"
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


def _spawn(monkeypatch, harness, *, usd=0.22, first_hold=False, subscription=False):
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

    def spawn(argv, *, prompt, cwd, env, protocol, **_):
        assert protocol.harness_id == harness
        assert Path(env["HOME"]) == cwd
        if protocol.harness_id == "codex":
            model = argv[argv.index("--model") + 1]
            calls.append((prompt, model))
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
    calls = _spawn(monkeypatch, harness)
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
        from dataclasses import replace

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


def test_native_runtime_hold_leaves_no_cell_and_resume_settles_once(
    tmp_path, monkeypatch
):
    calls = _spawn(monkeypatch, "claude-code", first_hold=True)
    plan = _plan(tmp_path)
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
        kernel.clock = 60
        kernel._wake.set()
        result = collection.run(_plan(tmp_path), progress=None, **options)
        assert len(kernel.submitted) == 1
    assert result["status_counts"] == {"ok": 1} and len(calls) == 2
    ledger = read_json(run_dir / "ledger.json")
    assert ledger["spent"] == {CLAUDE: 0.22}
    assert ledger["reserved"] == {} and "pending" not in ledger
    assert "unit_id" not in read_json(cell_path(run_dir, "Q01", CLAUDE))


def test_subscription_unit_uses_only_provisioned_access(tmp_path, monkeypatch):
    calls = _spawn(monkeypatch, "claude-code", subscription=True)
    plan = _plan(tmp_path, harness_auth="broker")
    with FixtureKernel() as kernel:
        result = collection.run(plan, progress=None, collection_kernel=_config(kernel))
    assert result["status_counts"] == {"ok": 1} and len(calls) == 1
    assert result["spent_usd_total"] == 0
    record = read_json(cell_path(Path(plan["run_dir"]), "Q01", CLAUDE))
    assert record["auth"] == record["cost"]["basis"] == "subscription"
    assert "fixture-oauth" not in str(record)


def test_failed_metered_unit_reconciles_without_a_cell(tmp_path, monkeypatch):
    from sew.insight import native

    calls = _spawn(monkeypatch, "claude-code")
    plan = _plan(tmp_path)
    run_dir = Path(plan["run_dir"])

    def fail(*_):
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


def test_query_writer_cap_counts_checkpoints_once_across_questions(
    tmp_path, monkeypatch
):
    calls = _spawn(monkeypatch, "claude-code")
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    doc = load_profiles([CLAUDE])[CLAUDE].raw
    doc["params"]["brief"] = "{{OBJECTIVE}}"
    collection.write_json(profiles / f"{CLAUDE}.json", doc)
    collection.write_json(profiles / "_shared.json", load_shared().raw)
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
        result = collection.run(plan(3), **options)
        first, second, retry, *native = kernel.submitted
        assert first[0]["stage"] == second[0]["stage"] == "query-writer"
        assert retry[0]["unit_id"] == second[0]["unit_id"] and retry[1] == 1
        assert [item["stage"] for item, _ in native] == ["native-cell", "native-cell"]
        assert "Correct these violations" in prompts[2]
    assert len(prompts) == result["model_calls_used"] == 3
    assert len(calls) == 2
    assert (
        read_json(run_dir / "query-writer" / "Q02.json")["objective"]
        == WRITTEN["objective"]
    )
