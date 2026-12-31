"""GROKLIVE-01: Grok Build runs live native-search cells on an account login home."""

from __future__ import annotations

import json
import shlex
import stat
from dataclasses import replace

import pytest
from packaging.version import InvalidVersion, Version

from sew.arms import ArmContract, audit_transcript
from sew.doctor import _reported_version, doctor
from sew.harness import HarnessRunConfig
from sew.harnesses import grok
from sew.harnesses.grok_protocol import PROMPT_FILE, GrokProtocol
from sew.live_harness import (
    LIVE_ENV,
    HarnessSummary,
    LiveHarnessRefused,
    ProcessOutcome,
    classify_live_outcome,
    run_live_harness,
)
from sew.runner import LIVE_HARNESS_UNSUPPORTED, LiveCellExecutor, MatrixCell
from sew.schema import SchemaError

NATIVE = ArmContract("native", "grok")


def _config(**overrides):
    values = dict(
        harness_id="grok",
        provider_id="native",
        task_id="grok-live-test",
        mode="live",
        model_id="grok-4.6",
    )
    values.update(overrides)
    return HarnessRunConfig(**values)


@pytest.fixture
def login_home(tmp_path):
    home = tmp_path / "login-home"
    home.mkdir()
    return home


def _init(tools=("web_search", "web_fetch"), source="oauth"):
    return {
        "type": "system",
        "subtype": "init",
        "session_id": "00000000-0000-4000-8000-000000000001",
        "model": "grok-4.6",
        "tools": list(tools),
        "apiKeySource": source,
    }


def _assistant(message_id, usage, content=()):
    return {
        "type": "assistant",
        "message": {"id": message_id, "model": "grok-4.6", "usage": usage, "content": list(content)},
    }


def _result(**overrides):
    event = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "num_turns": 1,
        "result": "BEGIN-JSONL\n{\"ok\": true}\nEND-JSONL",
        "usage": {
            "input_tokens": 1200,
            "output_tokens": 300,
            "cache_read_input_tokens": 4000,
            "cache_creation_input_tokens": 0,
            "output_tokens_details": {"reasoning_tokens": 100},
        },
    }
    event.update(overrides)
    return event


def test_native_arm_surface(tmp_path, login_home):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    surface = grok.arm_spawn(
        _config(), NATIVE, {}, scratch, {"GROK_HOME": str(login_home)}, harness_auth="account"
    )
    assert surface.harness_args[-2:] == ("--disallowed-tools", ",".join(grok.DENIED_TOOLS))
    assert {"--always-approve", "--no-subagents", "--no-memory"} <= set(surface.harness_args)
    assert surface.env["GROK_HOME"] == str(login_home)
    assert surface.env["HOME"] == surface.env["TMPDIR"] == str(scratch / "grok-user")
    assert stat.S_IMODE((scratch / "grok-user").stat().st_mode) == 0o700
    policy = json.loads(surface.mcp_config_path.read_text())
    assert policy["tools"] == ["web_fetch", "web_search"]
    assert policy["backend_search"] == ["web", "x"]
    assert stat.S_IMODE(surface.mcp_config_path.stat().st_mode) == 0o600
    # Neither allowed tool is denied, and the shell and file tools are.
    assert not grok.NATIVE_TOOLS & set(grok.DENIED_TOOLS)
    assert {"run_terminal_command", "write", "read_file"} <= set(grok.DENIED_TOOLS)


@pytest.mark.parametrize(
    "contract, config, env, auth, message",
    [
        (ArmContract("no-search", "grok"), {}, "home", "account", "unavailable: Grok"),
        (ArmContract("native", "grok", workspace_profile=True), {}, "home", "account", "unavailable: Grok"),
        (ArmContract("provider", "grok", provider_id="exa"), {}, "home", "account", "unavailable: Grok"),
        (ArmContract("floor", "grok"), {}, "home", "account", "unavailable: Grok"),
        (NATIVE, {}, "home", "broker", "bench-home"),
        (NATIVE, {}, None, "account", "GROK_HOME"),
        (NATIVE, {}, "relative", "account", "GROK_HOME"),
        (NATIVE, {"harness_args": ("--tools", "web_search")}, "home", "account", "caller harness arguments"),
        (NATIVE, {"model_id": None}, "home", "account", "explicit --model"),
    ],
)
def test_arm_refusals(tmp_path, login_home, contract, config, env, auth, message):
    source = {} if env is None else {"GROK_HOME": "login-home" if env == "relative" else str(login_home)}
    with pytest.raises(SchemaError, match=message):
        grok.arm_spawn(_config(**config), contract, {}, tmp_path, source, harness_auth=auth)


def test_prompt_goes_in_a_private_file(tmp_path):
    last_message = tmp_path / "last-message.txt"
    config = _config(harness_args=("--disallowed-tools", "write"))
    argv = GrokProtocol().prompt_argv("/opt/grok", config, last_message, "the prompt")
    assert argv[:7] == [
        "/opt/grok",
        "--prompt-file",
        str(tmp_path / PROMPT_FILE),
        "--cwd",
        str(tmp_path),
        "--output-format",
        "streaming-messages-json",
    ]
    assert argv[7:] == ["--model", "grok-4.6", "--disallowed-tools", "write"]
    assert (tmp_path / PROMPT_FILE).read_text() == "the prompt"
    assert stat.S_IMODE((tmp_path / PROMPT_FILE).stat().st_mode) == 0o600


def test_summarize_reads_the_closing_result():
    x_step = {"type": "tool_use", "id": "x1", "name": "X search:", "input": {"variant": "XSearch", "backend": True}}
    events = [
        _init(),
        _assistant("m1", {"input_tokens": 10, "output_tokens": 5}, [x_step]),
        _result(),
    ]
    summary = GrokProtocol().summarize(events, None)
    assert summary.final_text.startswith("BEGIN-JSONL")
    assert not summary.reported_error and summary.error_messages == ()
    assert summary.usage == {
        "input": 1200,
        "cached_input": 4000,
        "output": 200,
        "reasoning": 100,
        "total_billable": 5500,
        "cache_write": 0,
    }


@pytest.mark.parametrize(
    "init, message",
    [
        (_init(tools=("web_search", "web_fetch", "run_terminal_command")), "run_terminal_command"),
        (_init(tools=("web_search", "use_tool")), "use_tool"),
        (_init(source="user"), "apiKeySource oauth"),
        ({**_init(), "tools": None}, "did not list its tools"),
    ],
)
@pytest.mark.parametrize("prior_inits", [[], [_init()]], ids=["first-init", "later-init"])
def test_summarize_refuses_a_surface_outside_the_native_arm(init, message, prior_inits):
    summary = GrokProtocol().summarize([*prior_inits, init, _result()], None)
    assert summary.reported_error and summary.final_text is None
    assert message in summary.error_messages[0]


def test_summarize_refuses_a_result_without_init():
    result = _result()
    summary = GrokProtocol().summarize([result], None)
    assert summary == HarnessSummary(
        None,
        grok.usage_row(result["usage"]),
        ("Grok stream did not emit a system/init event",),
        True,
        False,
    )
    assert classify_live_outcome(ProcessOutcome(exit_code=0), summary).status == "harness_boot_failed"


@pytest.mark.parametrize("events", [[], [_init()]])
def test_summarize_incomplete_stream(events):
    assert GrokProtocol().summarize(events, None) == HarnessSummary(None, None, (), False, False)


def test_summarize_failed_result_and_turn_budget():
    events = [_init(), _result(subtype="error_max_turns", is_error=True, result="", errors=["max turns"])]
    summary = GrokProtocol().summarize(events, None)
    assert summary.reported_error and summary.harness_budget_hit
    assert summary.final_text is None
    assert summary.error_messages[0] == "max turns"


def test_running_usage_counts_each_turn_once():
    protocol, seen = GrokProtocol(), {}
    turn = _assistant("m1", {"input_tokens": 10, "cache_read_input_tokens": 90, "output_tokens": 5})
    protocol.running_usage(turn, seen)
    protocol.running_usage(turn, seen)
    protocol.running_usage(_assistant("m2", {"input_tokens": 1, "output_tokens": 1}), seen)
    assert len(seen) == 2 and sum(seen.values()) == 107
    assert protocol.is_ready(_init()) and not protocol.is_ready(turn)
    assert protocol.is_output(turn) and protocol.is_output(_result())


def test_running_usage_keeps_anonymous_turns_separate_from_message_ids():
    protocol, seen = GrokProtocol(), {}
    protocol.running_usage(_assistant(None, {"input_tokens": 10}), seen)
    protocol.running_usage(_assistant("0", {"input_tokens": 20}), seen)
    protocol.running_usage(_assistant("anon:0", {"input_tokens": 30}), seen)
    protocol.running_usage(_assistant("", {"input_tokens": 40}), seen)
    assert len(seen) == 4 and sum(seen.values()) == 100


def test_native_search_steps_are_not_contamination():
    content = [
        {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "q"}},
        {"type": "tool_use", "id": "f1", "name": "web_fetch", "input": {"url": "https://example.com"}},
        {"type": "tool_use", "id": "w1", "name": "Web search:", "input": {"variant": "WebSearch", "backend": True}},
        {"type": "tool_use", "id": "x1", "name": "X search:", "input": {"variant": "XSearch", "backend": True}},
    ]
    audit = audit_transcript(NATIVE, [_assistant("m1", {}, content)])
    assert not audit.contaminated
    # The audit reads client tool calls; the backend's server_tool_use blocks
    # are not tool-call events there, for any harness.
    assert set(audit.observed_tool_calls) == {"web_fetch", "Web search:", "X search:"}


def test_doctor_reads_the_version_token():
    assert _reported_version("grok 1.0.70 (f00dfeed)") == Version("1.0.70")
    assert _reported_version("1.17.3") == Version("1.17.3")
    with pytest.raises(InvalidVersion):
        _reported_version("grok dev-build")


@pytest.mark.parametrize(
    ("banner", "probe_exit", "qualified"),
    [
        ("grok 1.0.70 (f00dfeed)", 0, True),
        ("grok 1.0.71 (f00dfeed)", 0, False),
        ("grok 1.0.70-rc1", 0, False),
        ("grok dev-build (1.0.70)", 0, False),
        ("grok 1.0.70", 1, False),
    ],
)
def test_live_and_doctor_require_qualified_binary(
    tmp_path, login_home, monkeypatch, banner, probe_exit, qualified,
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sew.gap.sandbox.qualify_backend", lambda *a, **kw: None)
    task_started = tmp_path / "task-started"
    binary = tmp_path / "grok"
    binary.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then\n'
        '  [ -z "${GROK_HOME:-}" ] || exit 2\n'
        f"  printf '%s\\n' {shlex.quote(banner)}\n"
        f"  exit {probe_exit}\n"
        "fi\n"
        f": > {shlex.quote(str(task_started))}\n"
        f"printf '%s\\n' {shlex.quote(json.dumps(_init()))} {shlex.quote(json.dumps(_result()))}\n",
        encoding="utf-8",
    )
    binary.chmod(0o700)
    env = {
        LIVE_ENV: "1", "SEW_MODE": "standalone", "HOME": str(tmp_path),
        "PATH": ".", "GROK_HOME": str(login_home),
    }
    config = _config(harness_auth="account", prompt_text="Test prompt", timeout_seconds=5)

    assert ("grok: ok 1.0.70" in doctor(env)) is qualified
    assert not task_started.exists()
    if qualified:
        assert run_live_harness(config, tmp_path / "runs", environ=env).status == "succeeded"
    else:
        with pytest.raises(LiveHarnessRefused, match=r"Grok Build 1\.0\.70 required"):
            run_live_harness(config, tmp_path / "runs", environ=env)
    assert task_started.exists() is qualified


def test_live_suite_skips_grok_and_preflights_supported_cell(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(
        "sew.runner.prepare_arm_spawn", lambda config, *args, **kw: seen.append(config.harness_id)
    )
    codex = MatrixCell(
        suite_id="mixed", suite_version="1", task_id="current-fact-lookup-v1",
        provider_id="native", harness_id="codex", model_profile="default",
        repetition=1, run_id="codex-cell", required_operation="search", applicable=True,
    )
    grok_cell = replace(codex, harness_id="grok", run_id="grok-cell")
    executor = LiveCellExecutor(
        environ={LIVE_ENV: "1", "SEW_CODEX_BIN": "/bin/sh", "PATH": ""},
        harness_auth="account",
    )

    executor.preflight([grok_cell, codex], mode="live")
    result = executor.execute(grok_cell, tmp_path, mode="live")

    assert seen == ["codex"]
    assert (result.status, result.failure_category) == ("not_applicable", LIVE_HARNESS_UNSUPPORTED)
