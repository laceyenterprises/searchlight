"""Collection through a fake kernel with offline native harness and writer replies."""

import importlib
import json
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
from sew.cost_model import load_price_table, model_cost
from sew.insight import collection_units
from sew.insight.catalog import InsightError, load_profiles, load_shared
from sew.insight.grok import _MessagesProtocol
from sew.insight.publish import sanitize_cell
from sew.insight.run import cell_path, plan_run, read_json
from sew.kernel import HostKernel, KernelError, LocalKernel, run_units
from sew.kernel.runner import Reply, RunnerStop
from test_insight_native import SET_ID, _resolver
from test_insight_queries import WRITTEN
from test_work_unit import awaited, command_fixture

collection = importlib.import_module("sew.insight.run")
CLAUDE = "claude-native.search"
CODEX = "codex-native.search"
GROK_SEARCH = "grok-native.search"
GROK_RESEARCH = "grok-native.research"
EXTRACTOR = "fixture-extractor"
CLASSES = {
    "claude-code": ("first",),
    "codex": ("second",),
    "extractor": ("third",),
    "grok": ("fourth",),
}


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
                "fourth": {"grok-4.6"},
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
    monkeypatch.delenv("WORK_UNIT_CODEX_AUTH_JSON", raising=False)
    if subscription:
        monkeypatch.delenv("OPENAI_API_KEY")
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
                assert "WORK_UNIT_CODEX_AUTH_JSON" not in env
                home = Path(env["CODEX_HOME"])
                assert home.is_relative_to(cwd)
                assert 'cli_auth_credentials_store = "file"' in (home / "config.toml").read_text()
                assert read_json(home / "auth.json")["tokens"] == {
                    "access_token": "fixture-oauth"
                }
            else:
                assert env["CODEX_API_KEY"] == "fixture-only"
                assert not (Path(env["CODEX_HOME"]) / "auth.json").exists()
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


def _spawn_grok(monkeypatch, login, *, first_outcome=None):
    calls = []
    monkeypatch.setenv("SEW_HARNESS_LIVE", "1")
    monkeypatch.setenv("WORK_UNIT_HARNESS", "grok")
    monkeypatch.setenv("GROK_HOME", str(login))
    monkeypatch.setattr(collection, "now", lambda: "2026-12-22T00:00:00+00:00")
    monkeypatch.setattr(collection, "uuid4", lambda: UUID(int=1))
    executor = partial(collection.execute_cell, clock=lambda: 1)
    monkeypatch.setattr(collection, "execute_cell", executor)
    monkeypatch.setattr(collection_units, "execute_cell", executor)

    def spawn(argv, *, prompt, cwd, env, protocol, limits, cancel_event=None):
        assert protocol.harness_id == "grok"
        assert env["GROK_HOME"] == str(login) and Path(env["HOME"]) == cwd
        assert argv[argv.index("--tools") + 1] == "web_search,web_fetch"
        assert "--no-subagents" in argv and prompt == ""
        model = argv[argv.index("--model") + 1]
        brief = Path(argv[argv.index("--prompt-file") + 1]).read_text()
        turns = int(argv[argv.index("--max-turns") + 1])
        calls.append((brief, model, turns, limits.timeout_seconds))
        if cancel_event is not None:
            assert limits.max_total_tokens == 100_000_000
        if first_outcome is not None and len(calls) == 1:
            return first_outcome
        usage = {
            "input_tokens": 100,
            "cache_read_input_tokens": 60,
            "output_tokens": 10,
        }
        events = [
            {"type": "message_start", "message": {"model": model, "usage": usage}},
            {"type": "message_stop"},
            {
                "type": "assistant",
                "message": {
                    "model": model,
                    "content": [{"type": "text", "text": "Synthetic result."}],
                    "usage": usage,
                },
            },
            {"type": "result", "subtype": "success", "num_turns": 1, "usage": usage},
        ]
        seen = {}
        for event in events:
            protocol.running_usage(event, seen)
        assert sum(seen.values()) == 170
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


@pytest.mark.parametrize("arm", [GROK_SEARCH, GROK_RESEARCH])
def test_grok_command_cell_and_ledger_match_local_bytes(tmp_path, monkeypatch, arm):
    calls = _spawn_grok(monkeypatch, tmp_path / "fixture-login")
    local = _plan(tmp_path / "local", arm)
    remote = _plan(tmp_path / "remote", arm)
    assert collection.run(local, progress=None)["status_counts"] == {"ok": 1}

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
                    "--grok-worker-class",
                    "fourth",
                ]
            )
            == 0
        )
        [(unit, retry)] = kernel.submitted
        assert (unit["stage"], unit["role"], unit["model"], retry) == (
            "native-cell",
            "grok",
            "grok-4.6",
            None,
        )
        assert unit["budget"]["max_calls"] == 1
        result = kernel.collect("searchlight", unit["unit_id"], tmp_path / "result")

    for path in ("ledger.json", f"cells/Q01/{arm}.json"):
        assert (Path(remote["run_dir"]) / path).read_bytes() == (
            Path(local["run_dir"]) / path
        ).read_bytes()
    assert len(calls) == 2 and calls[0] == calls[1]
    [row] = result["usage"]
    assert row["model"] == "grok-4.6"
    assert (row["tokens_in"], row["tokens_cached"], row["tokens_out"]) == (160, 60, 10)
    assert row["tokens_cache_write"] is None
    assert row["billing_basis"] == "subscription"
    usage = {
        "input": row["tokens_in"] - row["tokens_cached"],
        "cached_input": row["tokens_cached"],
        "output": row["tokens_out"],
        "accounting_source": "measured",
    }
    table = load_price_table()
    price = model_cost(row["model"], usage, table)
    assert price["amount_usd"] == pytest.approx(0.00029)
    assert price["price_as_of"] == "2026-11-17"
    assert price["price_source"] == "https://docs.x.ai/developers/pricing"
    long_context = model_cost(row["model"], {**usage, "input": 199_940}, table)
    assert long_context["amount_usd"] is None
    assert (
        long_context["reason"]
        == "model:grok-4.6:long_context_rate_requires_per_request_usage"
    )


@pytest.mark.parametrize(
    ("diagnostic", "reason"),
    [
        ("quota_errors", "provider_quota_exhausted"),
        ("quota_result", "provider_quota_exhausted"),
        ("quota_error_type", "provider_quota_exhausted"),
        ("quota_numeric_code", "provider_quota_exhausted"),
        ("quota_message", "provider_quota_exhausted"),
        ("auth_error_code", "sign_in_required"),
        ("auth_result", "sign_in_required"),
        ("auth_blank_model", "sign_in_required"),
        ("auth_boot_timeout", "sign_in_required"),
        ("auth_stdout", "sign_in_required"),
        ("missing_home", "sign_in_required"),
    ],
)
def test_grok_host_hold_leaves_no_cell_and_resumes(
    tmp_path, monkeypatch, diagnostic, reason
):
    login = tmp_path / "fixture-login"
    first_outcome = None
    if diagnostic == "auth_boot_timeout":
        first_outcome = live_harness.ProcessOutcome(
            boot_timed_out=True, stderr_tail="Please sign in"
        )
    elif diagnostic == "auth_stdout":
        first_outcome = live_harness.ProcessOutcome(exit_code=1)
        live_harness._absorb_line(
            first_outcome,
            _MessagesProtocol(),
            b"Please sign in\n",
            datetime.now(UTC),
            {},
        )
    elif diagnostic in {"quota_numeric_code", "quota_message"}:
        error = (
            {"code": 429}
            if diagnostic == "quota_numeric_code"
            else {"message": "Too Many Requests"}
        )
        first_outcome = live_harness.ProcessOutcome(
            events=[{"event": {"type": "error", "error": error}}], exit_code=1
        )
    elif diagnostic in {"quota_error_type", "auth_error_code"}:
        label = (
            {"type": "rate_limit_error"}
            if diagnostic == "quota_error_type"
            else {"code": "authentication_error"}
        )
        event = {
            "type": "error",
            "error": {**label, "message": "Please try again later"},
        }
        first_outcome = live_harness.ProcessOutcome(
            events=[{"event": event}], exit_code=1
        )
    elif diagnostic != "missing_home":
        result = {"type": "result", "is_error": True}
        if diagnostic == "quota_errors":
            result.update(subtype="error", errors=["Usage limit reached"])
        elif diagnostic == "quota_result":
            result.update(subtype="error", result="Usage limit reached")
        elif diagnostic == "auth_blank_model":
            result["errors"] = ["Please sign in"]
        else:
            result["result"] = "Please sign in"
        events = []
        if diagnostic == "auth_blank_model":
            events.append(
                {"event": {"type": "message_start", "message": {"model": " "}}}
            )
        first_outcome = live_harness.ProcessOutcome(
            events=[*events, {"event": result}], exit_code=1
        )
    calls = _spawn_grok(monkeypatch, login, first_outcome=first_outcome)
    if diagnostic == "missing_home":
        monkeypatch.delenv("GROK_HOME")
    plan = _plan(tmp_path, GROK_SEARCH)
    run_dir = Path(plan["run_dir"])
    cell = cell_path(run_dir, "Q01", GROK_SEARCH)

    def disconnect(line):
        if f" held ({reason})" in line:
            raise KeyboardInterrupt

    with FixtureKernel() as kernel:
        options = {"collection_kernel": _config(kernel)}
        with pytest.raises(KeyboardInterrupt):
            collection.run(plan, progress=disconnect, **options)
        [(unit, _)] = kernel.submitted
        assert not cell.exists()
        held = kernel.collect("searchlight", unit["unit_id"], tmp_path / "held")
        assert held["reason"] == reason
        assert (
            held["outputs"] == [] and held["usage"] == [] and held["checkpoint"] == {}
        )
        ledger = read_json(run_dir / "ledger.json")
        assert ledger["pending"]["unit_id"] == unit["unit_id"]
        assert ledger["spent"] == {}
        assert len(calls) == (0 if diagnostic == "missing_home" else 1)
        monkeypatch.setenv("GROK_HOME", str(login))
        kernel.clock = 60
        assert collection.run(_plan(tmp_path, GROK_SEARCH), progress=None, **options)[
            "status_counts"
        ] == {"ok": 1}
        assert len(kernel.submitted) == 1

    assert read_json(cell)["status"] == "ok"
    assert "pending" not in read_json(run_dir / "ledger.json")


@pytest.mark.parametrize("close_first_turn", [True, False])
def test_grok_usage_keeps_prompt_tokens_across_turns(
    tmp_path, monkeypatch, close_first_turn
):
    protocol = _MessagesProtocol()
    seen = {}
    events = [
        {
            "type": "message_start",
            "message": {
                "usage": {
                    "input_tokens": 100,
                    "cache_read_input_tokens": 60,
                    "server_tool_use": {"web_search_requests": 2},
                }
            },
        },
        {
            "type": "message_delta",
            "usage": {
                "input_tokens": None,
                "cache_read_input_tokens": None,
                "output_tokens": 50,
                "server_tool_use": {
                    "web_search_requests": None,
                    "web_fetch_requests": 1,
                },
            },
        },
    ]
    if close_first_turn:
        events.append({"type": "message_stop"})
    events.append({"type": "message_start", "message": {"usage": {"input_tokens": 40}}})
    for event in events:
        protocol.running_usage(event, seen)
    assert seen["tokens"] == 250
    events.append({"type": "result", "subtype": "success", "result": "Completed."})
    _spawn_grok(
        monkeypatch,
        tmp_path / "fixture-login",
        first_outcome=live_harness.ProcessOutcome(
            events=[{"event": event} for event in events], exit_code=0
        ),
    )
    plan = _plan(tmp_path, GROK_SEARCH)
    assert collection.run(plan, progress=None)["status_counts"] == {"ok": 1}
    cell = read_json(cell_path(Path(plan["run_dir"]), "Q01", GROK_SEARCH))
    assert cell["usage"] == {
        "input_tokens": 140,
        "cache_read_input_tokens": 60,
        "output_tokens": 50,
    }
    assert cell["tool_counts"]["searches"] == 2
    assert cell["tool_counts"]["fetches"] == 1
    assert "request_usage" not in cell


@pytest.mark.parametrize("duration_ms", [401, 429])
@pytest.mark.parametrize("use_kernel", [False, True])
def test_grok_failure_preserves_scrubbed_detail_without_hold(
    tmp_path, monkeypatch, duration_ms, use_kernel
):
    failure = {
        "type": "result",
        "subtype": "error",
        "result": "Unexpected failure. Authorization: Bearer fixture-secret",
        "duration_ms": duration_ms,
    }
    _spawn_grok(
        monkeypatch,
        tmp_path / "fixture-login",
        first_outcome=live_harness.ProcessOutcome(
            events=[{"event": failure}], exit_code=1
        ),
    )
    plan = _plan(tmp_path, GROK_SEARCH)

    def reject_hold(line):
        assert " held (" not in line

    with FixtureKernel() as kernel:
        options = {"collection_kernel": _config(kernel)} if use_kernel else {}
        assert collection.run(plan, progress=reject_hold, **options)[
            "status_counts"
        ] == {"failed": 1}
    cell = read_json(cell_path(Path(plan["run_dir"]), "Q01", GROK_SEARCH))
    assert cell["error_class"] == "harness_failed"
    assert cell["response"] == ""
    assert cell["detail"].startswith("Unexpected failure.")
    assert "fixture-secret" not in cell["detail"]


@pytest.mark.parametrize("error_class", ["harness_failed", "harness_timeout"])
def test_grok_diagnostics_stay_local_on_publication(error_class):
    detail = "Partial synthetic answer. Could not read /Users/example/.grok/auth.json"
    cell = {"arm_id": GROK_SEARCH, "error_class": error_class, "detail": detail}
    public = sanitize_cell(cell)
    assert "detail" not in public
    assert cell["detail"] == detail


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


@pytest.mark.parametrize(
    ("arm", "harness"), [(CLAUDE, "claude-code"), (CODEX, "codex")]
)
def test_billed_quota_error_settles_without_retry(tmp_path, monkeypatch, arm, harness):
    calls = _spawn(monkeypatch, harness, usd=0.75)
    spawn = live_harness.spawn_and_capture

    def quota(*args, **kwargs):
        normal = spawn(*args, **kwargs)
        if arm == CODEX:
            events = [
                normal.events[0],
                {"event": {"type": "item.completed", "item": {"type": "web_search"}}},
                {
                    "event": {
                        "type": "turn.failed",
                        "error": {"message": "429 Too Many Requests"},
                    }
                },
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
        assert (
            collection.run(_plan(tmp_path, arm), **options)["spent_usd_total"] == spent
        )
        assert len(kernel.submitted) == len(calls) == 1


@pytest.mark.parametrize("subscription", [True, False])
def test_failed_codex_unit_settles_using_terminal_billing_basis(tmp_path, monkeypatch, subscription):
    from sew.kernel import runner

    _spawn(monkeypatch, "codex", subscription=subscription)
    if subscription:
        monkeypatch.setenv("WORK_UNIT_CODEX_AUTH_JSON", json.dumps({"tokens": {"access_token": "fixture-oauth"}}))
    write_json = runner.write_json

    def fail_output(path, value, **kwargs):
        if Path(path).name == collection_units.OUTPUT:
            raise OSError("fixture output write failure")
        return write_json(path, value, **kwargs)

    monkeypatch.setattr(runner, "write_json", fail_output)
    plan = _plan(tmp_path, CODEX, harness_auth="api-key" if subscription else "broker")
    with FixtureKernel() as kernel:
        result = collection.run(plan, progress=None, collection_kernel=_config(kernel))
    ledger = read_json(Path(plan["run_dir"]) / "ledger.json")
    if subscription:
        assert result["stopped"]["reason"] == "unit_failed"
        assert not ledger.get("unreconciled")
        assert ledger["spent"].get(CODEX, 0) == 0
    else:
        assert result["stopped"]["reason"] == "unreconciled_submission"
        assert ledger["unreconciled"]["reason"] == "unreconciled_submission"
        assert ledger["spent"][CODEX] == ledger["unreconciled"]["estimated_usd"] > 0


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
    assert (
        cli._insight_run_locked(args, {"followup_cells": 1}, collection_kernel=kernel)
        == "used worker"
    )


@pytest.mark.parametrize(
    ("arm", "harness", "requested_auth", "credential"),
    [
        (CLAUDE, "claude-code", "broker", "login"),
        (CODEX, "codex", "broker", "login"),
        (CODEX, "codex", "broker", "vended"),
        (CODEX, "codex", "api-key", "vended"),
        (CODEX, "codex", "broker", "api-key"),
        (CODEX, "codex", "broker", "stored-api-key"),
    ],
)
def test_native_unit_uses_provisioned_access(
    tmp_path, monkeypatch, arm, harness, requested_auth, credential
):
    subscription = credential in {"login", "vended"}
    calls = _spawn(monkeypatch, harness, subscription=subscription)
    if harness == "codex":
        home = tmp_path / "provisioned"
        home.mkdir()
        collection.write_json(
            home / "auth.json",
            {
                "tokens": {
                    "access_token": "fixture-oauth"
                    if credential == "login"
                    else "other-fixture"
                }
            },
        )
        monkeypatch.setenv("CODEX_HOME", str(home))
        if credential == "stored-api-key":
            monkeypatch.delenv("OPENAI_API_KEY")
            collection.write_json(
                home / "auth.json", {"OPENAI_API_KEY": "fixture-only"}
            )
        if credential in {"vended", "api-key"}:
            monkeypatch.setenv(
                "WORK_UNIT_CODEX_AUTH_JSON",
                json.dumps(
                    {
                        "auth_mode": "chatgpt",
                        "tokens": {"access_token": "fixture-oauth"},
                        "last_refresh": "2026-01-01T00:00:00Z",
                    }
                ),
            )
    plan = _plan(tmp_path, arm, harness_auth=requested_auth)
    with FixtureKernel() as kernel:
        result = collection.run(plan, progress=None, collection_kernel=_config(kernel))
    assert result["status_counts"] == {"ok": 1} and len(calls) == 1
    record = read_json(cell_path(Path(plan["run_dir"]), "Q01", arm))
    if subscription:
        assert record["auth"] == record["cost"]["basis"] == "subscription"
        assert result["spent_usd_total"] == 0
    else:
        assert record["auth"] == "api-key"
        assert result["spent_usd_total"] > 0
    assert "fixture-oauth" not in str(record)


@pytest.mark.parametrize("document", ["null", "[]"])
def test_malformed_codex_login_holds_for_sign_in(tmp_path, document):
    from sew.kernel.codex_auth import resolve_codex_unit_auth

    (tmp_path / "auth.json").write_text(document)
    with pytest.raises(RunnerStop) as stopped:
        resolve_codex_unit_auth({"CODEX_HOME": str(tmp_path)})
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
                "--set",
                SET_ID,
                "--state-root",
                str(tmp_path),
                "--profile-dir",
                str(profiles),
                "--arms",
                CLAUDE,
                "--questions",
                "Q01",
                "--kernel",
                "command",
                "--kernel-command",
                shlex.join(prefix),
                "--extractor-worker-class",
                CLASSES["extractor"][0],
                "--claude-code-worker-class",
                CLASSES["claude-code"][0],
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
    assert len(read_json(run_dir / "query-writer" / "Q02.json")["usage"]) == 2
    assert (
        read_json(run_dir / "query-writer" / "Q02.json")["objective"]
        == WRITTEN["objective"]
    )


def test_measured_local_writer_failure_survives_interrupted_kernel_resume(
    tmp_path, monkeypatch
):
    _spawn(monkeypatch, "claude-code")
    profiles = _writer_profiles(tmp_path / "profiles")

    def plan(limit):
        return _plan(
            tmp_path,
            profile_dir=profiles,
            extractor_model=EXTRACTOR,
            max_model_calls=limit,
        )

    def local_writer(_payload):
        return {}

    local_writer.usage = {"input": 10, "output": 2}
    with pytest.raises(InsightError, match="query writer reached --max-model-calls"):
        collection.run(plan(1), writer=lambda: local_writer, progress=None)

    run_dir = Path(plan(2)["run_dir"])

    def interrupt(line):
        if line.startswith("unit query-writer ") and line.endswith(" succeeded"):
            raise KeyboardInterrupt

    with FixtureKernel(writer=lambda *_: Reply(WRITTEN, 20, 4)) as kernel:
        options = {"collection_kernel": _config(kernel)}
        with pytest.raises(KeyboardInterrupt):
            collection.run(plan(2), progress=interrupt, **options)
        unit, _ = kernel.submitted[0]
        active = read_json(run_dir / "model-calls.json")["active_collection_writer"]
        assert active["unit_id"] == unit["unit_id"]
        result = collection.run(plan(2), progress=None, **options)

    assert result["status_counts"] == {"ok": 1}
    assert result["model_calls_used"] == 2
    usage = read_json(run_dir / "query-writer" / "Q01.json")["usage"]
    assert [row["tokens_in"] if row is not None else None for row in usage] == [10, 20]


def test_handled_invalid_writer_reply_allows_new_unit(tmp_path, monkeypatch):
    _spawn(monkeypatch, "claude-code")
    profiles = _writer_profiles(tmp_path / "profiles")
    doc = read_json(profiles / f"{CLAUDE}.json")
    variants = [f"{CLAUDE}.{name}" for name in ("second", "third")]
    for variant in variants:
        doc["variant"] = variant.rsplit(".", 1)[1]
        collection.write_json(profiles / f"{variant}.json", doc)
    attempts = []

    def writer(payload, _tokens, _seconds):
        attempts.append(payload)
        return Reply({} if len(attempts) <= 4 else WRITTEN, 10 * len(attempts), 4)

    def plan(arm, limit):
        return _plan(
            tmp_path,
            arm,
            profile_dir=profiles,
            extractor_model=EXTRACTOR,
            max_model_calls=limit,
            completed_statuses=frozenset({"ok", "empty", "refused"}),
        )

    with FixtureKernel(writer=writer) as kernel:
        options = {"progress": None, "collection_kernel": _config(kernel)}
        initial = plan(CLAUDE, 2)
        directory = Path(initial["run_dir"]) / "query-writer"
        failed = directory / "Q01.failed-usage.json"
        assert collection.run(initial, **options)["model_calls_used"] == 2
        assert [
            row["tokens_in"] for row in collection.failed_writer_usage_rows(read_json(failed))
        ] == [10, 20]

        run_dir = directory.parent
        counters_path = run_dir / "model-calls.json"
        counters = read_json(counters_path)
        unit, _ = kernel.submitted[0]
        counters["active_collection_writer"] = {
            "question_id": "Q01",
            "unit_id": unit["unit_id"],
            "max_calls": unit["budget"]["max_calls"],
        }
        collection.write_json(counters_path, counters)
        assert collection.run(plan(CLAUDE, 3), **options)["model_calls_used"] == 2
        assert [
            row["tokens_in"] for row in collection.failed_writer_usage_rows(read_json(failed))
        ] == [10, 20]
        assert collection.run(plan(variants[0], 4), **options)["model_calls_used"] == 4
        assert [
            row["tokens_in"] for row in collection.failed_writer_usage_rows(read_json(failed))
        ] == [10, 20, 30, 40]
        assert collection.run(plan(variants[1], 5), **options)["model_calls_used"] == 5
        writers = [
            unit for unit, _ in kernel.submitted if unit["stage"] == "query-writer"
        ]
        assert len({unit["unit_id"] for unit in writers}) == len(writers) == 3
        assert [row["tokens_in"] for row in read_json(directory / "Q01.json")["usage"]] == [
            10, 20, 30, 40, 50
        ]
        assert not failed.exists()
    assert len(attempts) == 5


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
        usage = read_json(run_dir / "query-writer" / "Q01.json")["usage"]
        assert usage[0] is None
        assert usage[1]["tokens_in"] == 10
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
