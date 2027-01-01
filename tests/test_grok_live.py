"""GROKLIVE-01: Grok Build runs live native-search cells on an account login home."""

from __future__ import annotations

import errno
import json
import shlex
import stat
import subprocess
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


def _answer():
    """The final assistant turn: its text, and the served model a real stream reports."""
    return _assistant("m-answer", {}, [{"type": "text", "text": "BEGIN-JSONL\n{\"ok\": true}\nEND-JSONL"}])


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
        f"printf '%s\\n' {shlex.quote(json.dumps(_init()))} {shlex.quote(json.dumps(_answer()))} {shlex.quote(json.dumps(_result()))}\n",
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


def test_x_search_spends_provider_calls(tmp_path):
    from datetime import UTC, datetime

    from sew import live_harness
    from sew.arms import provider_tool_calls

    def x_search(call_id):
        step = {"type": "tool_use", "id": call_id, "name": "X search:", "input": {"variant": "XSearch", "backend": True}}
        return _assistant(f"m-{call_id}", {}, [step])

    events = [x_search("x1"), x_search("x2"), x_search("x1"), x_search("x3")]
    assert [name for _, name in provider_tool_calls(NATIVE, events)] == ["X search:"] * 4
    protocol = GrokProtocol()
    outcome, seen, calls = ProcessOutcome(), {}, protocol.provider_call_meter()
    for event in events:
        live_harness._absorb_line(
            outcome, protocol, json.dumps(event).encode(), datetime.now(UTC), seen, NATIVE, calls
        )
    # A repeated id is one call: three distinct X searches exceed a two-call budget.
    assert outcome.provider_calls == 3 and outcome.provider_calls > 2
    assert not audit_transcript(NATIVE, events).contaminated


@pytest.mark.parametrize("result_text", [None, "", "  "])
def test_summarize_keeps_the_assistant_answer_without_result_text(result_text):
    answer = {"type": "text", "text": "Synthetic answer."}
    result = _result(result=result_text)
    if result_text is None:
        del result["result"]
    lookup = _assistant("m1", {}, [{"type": "text", "text": "Let me look this up."}])
    lookup["message"]["stop_reason"] = "tool_use"
    events = [_init(), lookup, _assistant("m2", {}, [answer]), result]
    assert GrokProtocol().summarize(events, None).final_text == "Synthetic answer."
    # A later assistant event without text does not hide the answer.
    trailing = [_init(), _assistant("m1", {}, [answer]), _assistant("m2", {}, []), result]
    assert GrokProtocol().summarize(trailing, None).final_text == "Synthetic answer."
    # A failed result never takes the assistant text as an answer.
    failed = GrokProtocol().summarize([*events[:-1], _result(is_error=True, result=result_text)], None)
    assert failed.final_text is None and failed.reported_error


def test_launch_uses_the_probed_release_when_the_install_link_moves(tmp_path, login_home, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sew.gap.sandbox.qualify_backend", lambda *a, **kw: None)
    bin_dir, link = tmp_path / "bin", tmp_path / "bin" / "grok"
    bin_dir.mkdir()
    releases = {}
    for version in ("1.0.70", "1.0.71"):
        release = tmp_path / "versions" / version / "grok"
        release.parent.mkdir(parents=True)
        releases[version] = release
    for version, release in releases.items():
        # The qualified release retargets the install link as its probe exits,
        # as an upgrade landing between probe and launch would.
        upgrade = (
            f"  /bin/ln -sfn {shlex.quote(str(releases['1.0.71']))} {shlex.quote(str(link))}\n"
            if version == "1.0.70"
            else ""
        )
        release.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "--version" ]; then\n'
            f"  printf '%s\\n' 'grok {version} (f00dfeed)'\n"
            f"{upgrade}"
            "  exit 0\n"
            "fi\n"
            f": > {shlex.quote(str(tmp_path / ('started-' + version)))}\n"
            f"printf '%s\\n' {shlex.quote(json.dumps(_init()))} {shlex.quote(json.dumps(_answer()))} {shlex.quote(json.dumps(_result()))}\n",
            encoding="utf-8",
        )
        release.chmod(0o700)
    link.symlink_to(releases["1.0.70"])
    env = {
        LIVE_ENV: "1", "SEW_MODE": "standalone", "HOME": str(tmp_path),
        "PATH": str(bin_dir), "GROK_HOME": str(login_home),
    }
    config = _config(harness_auth="account", prompt_text="Test prompt", timeout_seconds=5)

    assert run_live_harness(config, tmp_path / "runs", environ=env).status == "succeeded"
    assert link.resolve() == releases["1.0.71"].resolve()
    assert (tmp_path / "started-1.0.70").exists()
    assert not (tmp_path / "started-1.0.71").exists()


def test_summarize_prefers_the_cited_assistant_answer_to_the_result_text():
    source = "https://example.com/synthetic"
    answer = {"type": "text", "text": "Synthetic answer.", "citations": [{"url": source}]}
    events = [_init(), _assistant("m1", {}, [answer]), _result(result="Synthetic answer.")]
    summary = GrokProtocol().summarize(events, None)
    assert summary.final_text == f"Synthetic answer. [source]({source})"
    # A closing turn without text leaves the result string as the answer.
    events[1] = _assistant("m1", {}, [])
    assert GrokProtocol().summarize(events, None).final_text == "Synthetic answer."


@pytest.mark.parametrize("tools", [[], ["web_search"], ["web_fetch"]])
def test_summarize_refuses_an_incomplete_native_surface(tools):
    summary = GrokProtocol().summarize([_init(tools=tuple(tools)), _result()], None)
    assert summary.final_text is None and summary.reported_error
    assert "did not offer the native tools" in summary.error_messages[0]


def _meter(events):
    from datetime import UTC, datetime

    from sew import live_harness

    protocol = GrokProtocol()
    outcome, seen, calls = ProcessOutcome(), {}, protocol.provider_call_meter()
    for event in events:
        live_harness._absorb_line(
            outcome, protocol, json.dumps(event).encode(), datetime.now(UTC), seen, NATIVE, calls
        )
    return outcome.provider_calls


def _step(call_id):
    return {"type": "tool_use", "id": call_id, "name": "Web search:", "input": {"variant": "WebSearch", "backend": True}}


def _step_result(call_id, action):
    content = {"id": call_id, "status": "completed", "action": {"type": action, "url": "https://example.com/page"}}
    return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": call_id, "content": json.dumps(content)}]}}


def _page_reads():
    """Two server searches, then three backend steps that each open a page."""
    search = [
        {"type": "server_tool_use", "id": f"ws_s_call-1-{n}", "name": "web_search", "input": {"query": "q"}}
        for n in (0, 1)
    ]
    events = [_init(), _assistant("m1", {}, [*search, _step("ws_s_call-1-2")]), _step_result("ws_s_call-1-2", "open_page")]
    for n in (3, 4):
        events += [_assistant(f"m{n}", {}, [_step(f"ws_s_call-1-{n}")]), _step_result(f"ws_s_call-1-{n}", "open_page")]
    usage = {**_result()["usage"], "server_tool_use": {"web_search_requests": 2}}
    answer = _assistant("m5", {}, [{"type": "text", "text": "Synthetic answer."}])
    return [*events, answer, _result(usage=usage)]


def _fake_grok(tmp_path, events, env_dump=None, *, stderr=None, exit_code=0):
    """A qualified Grok binary that prints ``events`` (and its environment, if asked)."""
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    binary = tmp_path / "grok"
    binary.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then printf \'%s\\n\' \'grok 1.0.70 (f00dfeed)\'; exit 0; fi\n'
        + (f"/usr/bin/env > {shlex.quote(str(env_dump))}\n" if env_dump else "")
        + (f"printf '%s\\n' {shlex.quote(stderr)} >&2\n" if stderr else "")
        + f"/bin/cat {shlex.quote(str(transcript))}\nexit {exit_code}\n",
        encoding="utf-8",
    )
    binary.chmod(0o700)
    return binary


def test_server_search_and_fetch_exceed_a_one_call_cap():
    search = {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "q"}}
    fetch = {"type": "tool_use", "id": "toolu_1", "name": "web_fetch", "input": {"url": "https://example.com"}}
    step = {"type": "tool_use", "id": "w1", "name": "Web search:", "input": {"variant": "WebSearch", "backend": True}}
    events = [_init(), _assistant("m1", {}, [search, fetch]), _assistant("m2", {}, [search]), _result()]
    # The server search counts, and its repeated block is the same search.
    assert _meter(events) == 2 > 1
    # A backend step is a call of its own, as in the Grok Insight adapter: a
    # search until its result reports a page read.
    events[2] = _assistant("m2", {}, [search, step])
    assert _meter(events) == 3
    assert _meter([*events[:3], _step_result("w1", "open_page"), events[3]]) == 3


def test_backend_page_reads_count_as_fetches():
    # Two searches (ids and counter agree) and three page reads: five calls.
    assert _meter(_page_reads()) == 5
    # A step whose result reports another action stays a search.
    events = _page_reads()
    events[2] = _step_result("ws_s_call-1-2", "search")
    assert _meter(events) == 5


@pytest.mark.parametrize(("cap", "status"), [(3, "budget_exhausted"), (5, "succeeded")])
def test_live_runner_caps_backend_page_reads(tmp_path, login_home, monkeypatch, cap, status):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sew.gap.sandbox.qualify_backend", lambda *a, **kw: None)
    _fake_grok(tmp_path, _page_reads())
    env = {LIVE_ENV: "1", "SEW_MODE": "standalone", "HOME": str(tmp_path), "PATH": ".", "GROK_HOME": str(login_home)}
    config = _config(harness_auth="account", prompt_text="Test prompt", timeout_seconds=5, max_provider_calls=cap)
    assert run_live_harness(config, tmp_path / "runs", environ=env).status == status


def test_meter_keeps_its_totals_as_calls_arrive():
    from sew.harnesses.grok_protocol import ProviderCallMeter

    meter = ProviderCallMeter()
    assert meter.observe([("search", f"s{n}") for n in range(3)]) == 3
    assert meter.observe([("step", "p1"), ("reported-search", 2)]) == 4
    # A page read moves its step from searches to fetches.
    assert meter.observe([("opened", "p1")]) == 4
    assert (meter._counts, meter._reported) == ({"search": 3, "fetch": 1, "call": 0}, {"search": 2, "fetch": 0})
    assert meter.observe([("reported-fetch", 4), ("call", "x1"), ("call", "x1")]) == 3 + 4 + 1


def test_closing_counters_reconcile_server_calls_without_events():
    usage = {**_result()["usage"], "server_tool_use": {"web_search_requests": 3, "web_fetch_requests": 1}}
    assert _meter([_init(), _assistant("m1", {}, []), _result(usage=usage)]) == 4
    # Counters and events are two views of the same calls: the larger one counts.
    search = {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {}}
    usage["server_tool_use"] = {"web_search_requests": 1}
    assert _meter([_init(), _assistant("m1", {}, [search]), _result(usage=usage)]) == 1


def test_grok_environment_drops_other_providers_credentials():
    from sew.live_harness import child_environment

    foreign = {
        "OPENAI_API_KEY": "synthetic", "ANTHROPIC_AUTH_TOKEN": "synthetic",
        "ANTHROPIC_API_KEY": "synthetic", "CODEX_HOME": "/synthetic", "CLAUDE_CONFIG_DIR": "/synthetic",
    }
    inherited = {**foreign, "PATH": "/usr/bin", "LC_ALL": "C", "SEW_LITELLM_API_KEY": "synthetic"}
    supplied = {"OPENAI_API_KEY": "caller", "SEW_LITELLM_API_KEY": "caller", "XAI_API_KEY": "caller",
                "SYNTHETIC_SERVICE_TOKEN": "caller", "GROK_HOME": "/home"}
    config = replace(_config(harness_auth="account"), env=supplied)
    env = child_environment(config, inherited)
    assert set(env) == {"PATH", "LC_ALL", "GROK_HOME"}
    assert env["PATH"] == "/usr/bin" and env["GROK_HOME"] == "/home"
    # Other harnesses keep their own credentials.
    claude = replace(config, harness_id="claude-code", env={})
    assert child_environment(claude, inherited)["ANTHROPIC_API_KEY"] == "synthetic"


def test_launched_grok_sees_only_its_allowlist(tmp_path, login_home, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sew.gap.sandbox.qualify_backend", lambda *a, **kw: None)
    dump = tmp_path / "grok-env.txt"
    _fake_grok(tmp_path, [_init(), _answer(), _result()], env_dump=dump)
    env = {LIVE_ENV: "1", "SEW_MODE": "standalone", "HOME": str(tmp_path), "PATH": ".",
           "GROK_HOME": str(login_home), "OPENAI_API_KEY": "synthetic", "ANTHROPIC_AUTH_TOKEN": "synthetic"}
    config = _config(harness_auth="account", prompt_text="Test prompt", timeout_seconds=5,
                     env={"SEW_LITELLM_API_KEY": "synthetic", "XAI_API_KEY": "synthetic"})
    assert run_live_harness(config, tmp_path / "runs", environ=env).status == "succeeded"
    seen = {line.split("=", 1)[0] for line in dump.read_text(encoding="utf-8").splitlines() if "=" in line}
    assert {"HOME", "TMPDIR", "GROK_HOME"} <= seen
    assert seen <= set(grok.TASK_ENV) | {"PWD", "SHLVL", "_", "OLDPWD"}


@pytest.mark.parametrize(
    ("model", "arm", "auth", "message"),
    [
        (None, "native", None, "explicit --model"),
        ("grok-4.6", "exa", None, "unavailable"),
        ("grok-4.6", "no-search", None, "unavailable"),
        ("grok-4.6", "native", "litellm", "account login home"),
    ],
)
def test_dry_run_refuses_what_the_launch_refuses(tmp_path, login_home, model, arm, auth, message):
    from sew import oss
    from sew.host import HostUnavailable

    standalone = {"SEW_MODE": "standalone", "HOME": str(tmp_path), "GROK_HOME": str(login_home)}
    with pytest.raises(HostUnavailable, match=message):
        oss.cell_plan("grok", model, arm, requested_auth=auth, env=standalone)
    plan = oss.cell_plan("grok", "grok-4.6", "native", requested_auth="account", env=standalone)
    assert "grok-4.6" in plan and "GROK_HOME" in plan


def test_dry_run_resolves_omitted_auth_like_the_launch(tmp_path, login_home, monkeypatch):
    from sew import broker_auth, oss
    from sew.host import HostUnavailable

    standalone = {"SEW_MODE": "standalone", "HOME": str(tmp_path), "GROK_HOME": str(login_home)}
    # A standalone host resolves omitted auth to the account login home.
    assert "auth      account" in oss.cell_plan("grok", "grok-4.6", "native", env=standalone)
    # A host whose default is broker auth refuses the plan, as the launch does.
    monkeypatch.setattr(broker_auth, "auth_source", lambda requested, env, model_id=None: requested or "broker")
    with pytest.raises(HostUnavailable, match="account login home"):
        oss.cell_plan("grok", "grok-4.6", "native", env=standalone)


@pytest.mark.parametrize("login", [None, "relative/login-home", "absent"])
def test_dry_run_refuses_a_login_home_the_launch_refuses(tmp_path, login):
    from sew import oss
    from sew.host import HostUnavailable

    standalone = {"SEW_MODE": "standalone", "HOME": str(tmp_path)}
    if login is not None:
        standalone["GROK_HOME"] = str(tmp_path / login) if login == "absent" else login
    with pytest.raises(HostUnavailable, match="GROK_HOME must name an account login home"):
        oss.cell_plan("grok", "grok-4.6", "native", requested_auth="account", env=standalone)


def test_cli_dry_run_refuses_an_inaccessible_login_home(login_home, monkeypatch, capsys):
    from sew.cli import main

    monkeypatch.setenv("SEW_MODE", "standalone")
    monkeypatch.setenv("GROK_HOME", str(login_home))
    path_type = type(login_home)
    is_dir = path_type.is_dir

    def check_directory(path, *args, **kwargs):
        if path == login_home:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return is_dir(path, *args, **kwargs)

    monkeypatch.setattr(path_type, "is_dir", check_directory)
    assert main([
        "run-live-harness", "--harness", "grok", "--model", "grok-4.6",
        "--arm", "native", "--harness-auth", "account", "--dry-run",
    ]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("sew: error: unavailable: cannot check the GROK_HOME")
    assert "Permission denied" in captured.err and "`hq grok bench-home`" in captured.err


def _probe_binary(tmp_path, *, slow_first=0, exit_code=0):
    """A Grok binary whose first ``slow_first`` probes hang; each probe is counted."""
    probes = tmp_path / "probes"
    binary = tmp_path / "grok"
    binary.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then\n'
        f"  printf 'x\\n' >> {shlex.quote(str(probes))}\n"
        f"  if [ \"$(/usr/bin/wc -l < {shlex.quote(str(probes))})\" -le {slow_first} ]; then exec /bin/sleep 5; fi\n"
        "  printf '%s\\n' 'grok 1.0.70 (f00dfeed)'\n"
        f"  exit {exit_code}\n"
        "fi\n"
        f"printf '%s\\n' {shlex.quote(json.dumps(_init()))} {shlex.quote(json.dumps(_answer()))} {shlex.quote(json.dumps(_result()))}\n",
        encoding="utf-8",
    )
    binary.chmod(0o700)
    return binary, probes


def _count(path):
    return len(path.read_text(encoding="utf-8").splitlines()) if path.exists() else 0


@pytest.fixture
def quick_probe(monkeypatch):
    monkeypatch.setattr(grok, "VERSION_PROBE_TIMEOUT", 0.5)
    monkeypatch.setattr(grok, "_sleep", lambda seconds: None)


def test_launch_retries_a_version_probe_that_times_out(tmp_path, login_home, monkeypatch, quick_probe):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sew.gap.sandbox.qualify_backend", lambda *a, **kw: None)
    _, probes = _probe_binary(tmp_path, slow_first=1)
    env = {LIVE_ENV: "1", "SEW_MODE": "standalone", "HOME": str(tmp_path), "PATH": ".", "GROK_HOME": str(login_home)}
    config = _config(harness_auth="account", prompt_text="Test prompt", timeout_seconds=5)
    assert run_live_harness(config, tmp_path / "runs", environ=env).status == "succeeded"
    assert _count(probes) == 2


def test_version_probe_retries_are_bounded_and_failures_are_final(tmp_path, quick_probe):
    binary, probes = _probe_binary(tmp_path, slow_first=99)
    assert "after 3 attempts" in grok.version_refusal(str(binary), {"PATH": "/usr/bin:/bin"})
    assert _count(probes) == 3
    # A probe that ran and exited nonzero is not retried.
    probes.unlink()
    binary, probes = _probe_binary(tmp_path, exit_code=1)
    assert grok.version_refusal(str(binary), {"PATH": "/usr/bin:/bin"}).startswith("version check failed;")
    assert _count(probes) == 1


def test_version_probe_retries_only_transient_os_errors(monkeypatch, quick_probe):
    import errno as errnos

    calls = []

    def probe(binary, env):
        calls.append(binary)
        raise OSError(errnos.ETXTBSY if len(calls) == 1 else errnos.ENOENT, "synthetic")

    monkeypatch.setattr(grok, "_probe_version", probe)
    assert grok.version_refusal("/synthetic/grok", {}).startswith("version check failed;")
    assert calls == ["/synthetic/grok"] * 2


def test_version_probe_retries_an_io_error(monkeypatch, quick_probe):
    import errno as errnos

    calls = []

    def probe(binary, env):
        calls.append(binary)
        if len(calls) == 1:
            raise OSError(errnos.EIO, "synthetic")
        return subprocess.CompletedProcess([binary, "--version"], 0, stdout="grok 1.0.70 (f00dfeed)\n", stderr="")

    monkeypatch.setattr(grok, "_probe_version", probe)
    assert grok.version_refusal("/synthetic/grok", {}) is None
    assert calls == ["/synthetic/grok"] * 2


def test_summarize_keeps_an_answer_with_malformed_citation_metadata():
    blocks = [
        {"type": "text", "text": "Synthetic answer.", "citation_urls": None, "citations": None},
        {"type": "text", "text": " More.", "citation_urls": ["https://example.com/a", None, 3], "citations": [{"url": None}]},
    ]
    events = [_init(), _assistant("m1", {}, blocks), _result()]
    assert GrokProtocol().summarize(events, None).final_text == "Synthetic answer. More. [source](https://example.com/a)"


def test_turn_counters_spend_provider_calls():
    turn = {"server_tool_use": {"web_fetch_requests": 2}}
    # A turn's counter covers calls no event showed, once per message id.
    assert _meter([_init(), _assistant("m1", turn, []), _assistant("m1", turn, []), _result()]) == 2
    # Distinct turns add up, and the closing counter is a floor on the sum.
    assert _meter([_init(), _assistant("m1", turn, []), _assistant("m2", turn, []), _result()]) == 4
    closing = {**_result()["usage"], "server_tool_use": {"web_fetch_requests": 2}}
    assert _meter([_init(), _assistant("m1", turn, []), _result(usage=closing)]) == 2


def test_live_runner_caps_turn_counted_calls(tmp_path, login_home, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sew.gap.sandbox.qualify_backend", lambda *a, **kw: None)
    answer = _assistant("m1", {"server_tool_use": {"web_fetch_requests": 2}}, [{"type": "text", "text": "Synthetic answer."}])
    _fake_grok(tmp_path, [_init(), answer, _result()])
    env = {LIVE_ENV: "1", "SEW_MODE": "standalone", "HOME": str(tmp_path), "PATH": ".", "GROK_HOME": str(login_home)}
    config = _config(harness_auth="account", prompt_text="Test prompt", timeout_seconds=5, max_provider_calls=1)
    assert run_live_harness(config, tmp_path / "runs", environ=env).status == "budget_exhausted"


def test_live_runner_refuses_an_answer_from_another_served_model(tmp_path, login_home, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sew.gap.sandbox.qualify_backend", lambda *a, **kw: None)
    answer = _assistant("m1", {}, [{"type": "text", "text": "Synthetic answer."}])
    answer["message"]["model"] = "grok-4.7"
    _fake_grok(tmp_path, [_init(), answer, _result()])
    env = {LIVE_ENV: "1", "SEW_MODE": "standalone", "HOME": str(tmp_path), "PATH": ".", "GROK_HOME": str(login_home)}
    config = _config(harness_auth="account", prompt_text="Test prompt", timeout_seconds=5)
    result = run_live_harness(config, tmp_path / "runs", environ=env)
    assert (result.status, result.failure_category) == ("failed", "harness_reported_error")
    assert GrokProtocol().served_model_refusal([answer], "grok-4.6") == "Grok served grok-4.7, not the requested grok-4.6"
    assert GrokProtocol().served_model_refusal([_answer()], "grok-4.6") is None


@pytest.mark.parametrize(
    ("stream", "stderr", "exit_code", "status", "category"),
    [
        ("no-model-turn", None, 0, "failed", "harness_reported_error"),
        ("tool-then-answer", None, 0, "failed", "harness_reported_error"),
        ("tool-then-result", None, 0, "failed", "harness_reported_error"),
        ("result-only", None, 0, "failed", "harness_reported_error"),
        ("result-only", "recovered from network error", 0, "failed", "harness_reported_error"),
        ("result-only", "invalid API key", 1, "harness_boot_failed", "harness_auth_failed"),
        ("result-only", "network error", 1, "provider_unavailable", "provider_unavailable"),
        ("blank-result", None, 0, "failed", "empty_final_answer"),
    ],
)
def test_live_runner_classifies_results_without_a_served_model(
    tmp_path, login_home, monkeypatch, stream, stderr, exit_code, status, category
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sew.gap.sandbox.qualify_backend", lambda *a, **kw: None)
    answer = _answer()
    del answer["message"]["model"]
    # The init event names the configured model, not the served one, so it does not verify the answer.
    events = [_init()]
    if stream in ("tool-then-answer", "tool-then-result"):
        tool_turn = _assistant("m-tool", {}, [_step("tool-1")])
        tool_turn["message"]["stop_reason"] = "tool_use"
        events.append(tool_turn)
    if stream in ("no-model-turn", "tool-then-answer"):
        events.append(answer)
    events.append(_result(result="   ") if stream == "blank-result" else _result())
    _fake_grok(tmp_path, events, stderr=stderr, exit_code=exit_code)
    env = {LIVE_ENV: "1", "SEW_MODE": "standalone", "HOME": str(tmp_path), "PATH": ".", "GROK_HOME": str(login_home)}
    config = _config(harness_auth="account", prompt_text="Test prompt", timeout_seconds=5)
    result = run_live_harness(config, tmp_path / "runs", environ=env)
    assert (result.status, result.failure_category) == (status, category)
    artifact = result.bundle_dir / "artifacts" / "final-answer.json"
    assert json.loads(artifact.read_text())["answer"] is None
    assert GrokProtocol().served_model_refusal([_init(), answer], "grok-4.6") == (
        "Grok reported no served model for the answer turn, so the answer is not verified as grok-4.6"
    )


@pytest.mark.parametrize(("start_id", "verified"), [("m-answer", True), ("m-tool", False), (None, False)])
def test_message_start_only_verifies_its_own_answer_turn(start_id, verified):
    answer = _answer()
    del answer["message"]["model"]
    start = {"type": "message_start", "message": {"id": start_id, "model": "grok-4.6"}}
    refusal = GrokProtocol().served_model_refusal([_init(), start, answer], "grok-4.6")
    assert (refusal is None) == verified


def _settled(events):
    """The meter's streaming lower bound after ``events``, and its final count."""
    protocol, meter = GrokProtocol(), GrokProtocol().provider_call_meter()
    bound = 0
    for ordinal, event in enumerate(events):
        bound = meter.observe(protocol.provider_calls_in(NATIVE, event, ordinal))
    return bound, meter.settle()


def test_pending_step_counts_only_beyond_counter_slack():
    fetched = {"server_tool_use": {"web_fetch_requests": 1}}
    step_turn = _assistant("m1", fetched, [_step("s1")])
    # The turn's fetch counter may be the pending step's own page read: one call, not two.
    assert _settled([_init(), step_turn]) == (1, 2)
    # Its result shows the page read, so the final count agrees.
    assert _settled([_init(), step_turn, _step_result("s1", "open_page")]) == (1, 1)
    # A step that turns out to be a search is a second call.
    assert _settled([_init(), step_turn, _step_result("s1", "search")]) == (2, 2)
    # Without a counter to absorb it, a pending step counts at once.
    assert _settled([_init(), _assistant("m1", {}, [_step("s1")])]) == (1, 1)


def test_reused_step_id_does_not_hide_a_search():
    # A malformed stream reuses a pending step's id for a fetch: the id is a fetch, no longer pending,
    # so the counter's slack cannot absorb the confirmed search beside it.
    reuse = [
        {"type": "server_tool_use", "id": "s2", "name": "web_search", "input": {"query": "q"}},
        {"type": "server_tool_use", "id": "s1", "name": "web_fetch", "input": {"url": "https://example.com/page"}},
    ]
    events = [_init(), _assistant("m1", {}, [_step("s1")]),
              _assistant("m2", {"server_tool_use": {"web_fetch_requests": 2}}, reuse)]
    assert _settled(events) == (3, 3)


@pytest.mark.parametrize(
    ("action", "status"), [("open_page", "succeeded"), ("search", "budget_exhausted"), (None, "budget_exhausted")]
)
def test_live_runner_does_not_double_count_a_pending_page_read(tmp_path, login_home, monkeypatch, action, status):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sew.gap.sandbox.qualify_backend", lambda *a, **kw: None)
    step_turn = _assistant("m1", {"server_tool_use": {"web_fetch_requests": 1}}, [_step("s1")])
    # One page read under a cap of one call succeeds; a search beside the counted read is a second call.
    # A step that never gets a result settles as a search when the stream ends, so the cap holds there too.
    results = [_step_result("s1", action)] if action else []
    _fake_grok(tmp_path, [_init(), step_turn, *results, _answer(), _result()])
    env = {LIVE_ENV: "1", "SEW_MODE": "standalone", "HOME": str(tmp_path), "PATH": ".", "GROK_HOME": str(login_home)}
    config = _config(harness_auth="account", prompt_text="Test prompt", timeout_seconds=5, max_provider_calls=1)
    assert run_live_harness(config, tmp_path / "runs", environ=env).status == status
