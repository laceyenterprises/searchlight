"""Offline requests and cell receipts for the per-question native arms."""

import json
import tomllib
from copy import deepcopy
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from sew import live_harness
from sew.arms import prepare_arm_spawn
from sew.cli import main
from sew.cost_model import load_price_table
from sew.harness import HarnessRunConfig
from sew.insight.catalog import (
    KEY_SLOTS,
    InsightError,
    load_profiles,
    load_shared,
    parse_profile,
    placeholders,
    request_body,
)
from sew.insight.report import score
from sew.insight.run import (
    dry_run_view,
    execute_cell,
    plan_run,
    read_json,
    reprice,
    run,
    write_json,
)
from sew.providers import CredentialResolver, HttpResponse

SET_ID = "software-factories-2026-11"
QUESTION = {
    "id": "Q01",
    "text": "How does a synthetic service find records?",
    "freshness_days": 7,
}
RUN_DATE = date(2026, 12, 11)
KEY = "synthetic-credential-f353c63"
GEMINI = (
    "gemini.research",
    "gemini.research.max",
    "gemini.research.grounding",
    "gemini.search",
)


class Transport:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    def request(self, method, url, *, headers, json_body, timeout_seconds):
        self.calls.append((method, url, headers, deepcopy(json_body)))
        return HttpResponse(200, next(self.responses))


def _resolver(**values):
    return CredentialResolver(environ={"SEW_MODE": "standalone", **values})


def _execute(
    arm, resolver, transport=None, *, profile=None, run_date=RUN_DATE, harness_auth=None
):
    profile = profile or load_profiles([arm])[arm]
    values = placeholders(QUESTION, profile, load_shared(), run_date)
    return execute_cell(
        profile,
        QUESTION,
        values=values,
        transport=transport or Transport(),
        resolver=resolver,
        sleep=lambda _: None,
        harness_auth=harness_auth,
    )


@pytest.mark.parametrize(
    "budget", [None, True, "2.0", 0, -1, float("inf"), float("nan")]
)
def test_claude_code_profile_requires_a_positive_finite_budget(budget):
    doc = deepcopy(load_profiles(["claude-native.search"])["claude-native.search"].raw)
    if budget is None:
        del doc["params"]["max_budget_usd"]
    else:
        doc["params"]["max_budget_usd"] = budget
    with pytest.raises(
        InsightError, match="max_budget_usd must be a positive finite number"
    ):
        parse_profile(doc, "fixture")


def test_claude_code_dry_run_reserves_the_harness_budget(tmp_path):
    arm = "claude-native.search"
    profile = load_profiles([arm])[arm]
    budget = profile.params["max_budget_usd"]
    assert profile.est_cost_usd < budget
    plan = plan_run(
        SET_ID,
        arms=[arm],
        question_ids=["Q01"],
        state_root=tmp_path,
        max_usd=budget - 0.01,
    )
    preview = dry_run_view(plan)
    assert preview["cells"][0]["est_usd"] == budget
    assert preview["est_usd_by_arm"][arm] == budget
    assert not preview["fits_cap"]


def test_codex_research_dry_run_discloses_advisory_caps(tmp_path):
    arm = "codex-native.research"
    plan = plan_run(SET_ID, arms=[arm], question_ids=["Q01"], state_root=tmp_path)
    assert dry_run_view(plan)["unverified_fields"][arm] == [
        "params.max_fetches",
        "params.max_searches",
        "params.max_turns",
    ]


@pytest.mark.parametrize("vendor", ["anthropic", "openai", "xai", "gemini"])
def test_key_slots_resolve_direct_values_and_refs(vendor):
    slot = f"{vendor.upper()}_API_KEY"
    name = f"SEW_{slot}"
    assert KEY_SLOTS[slot] == vendor
    assert _resolver(**{name: KEY}).resolve(vendor) == (KEY, name)
    assert (
        _resolver(**{name + "_REF": "env:SYNTHETIC_KEY", "SYNTHETIC_KEY": KEY}).resolve(
            vendor
        )[0]
        == KEY
    )


def test_pending_terms_are_visible_without_resolving_keys_or_sending(tmp_path, capsys):
    plan = plan_run(SET_ID, arms=["gemini"], question_ids=["Q01"], state_root=tmp_path)
    assert not plan["profiles"] and not plan["cells"]
    assert set(plan["not_run"]) == set(GEMINI)
    assert set(GEMINI) <= plan_run(SET_ID, question_ids=["Q01"])["not_run"].keys()
    assert all(
        entry["status"] == "not run: vendor terms" for entry in plan["not_run"].values()
    )
    assert all(
        reason.startswith("terms gate: written permission")
        for reason in plan["not_runnable"].values()
    )
    assert dry_run_view(plan)["not_run"] == plan["not_run"]

    assert (
        main(
            [
                "insight",
                "run",
                "--set",
                SET_ID,
                "--arms",
                "gemini",
                "--questions",
                "Q01",
                "--state-root",
                str(tmp_path),
                "--dry-run",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["not_run"] == plan["not_run"]
    assert not Path(plan["run_dir"]).exists()

    transport = Transport()
    resolver = _resolver(SEW_GEMINI_API_KEY=KEY)
    for arm in GEMINI:
        assert _execute(arm, resolver, transport)["status"] == "not run: vendor terms"
    run(plan, transport=transport, resolver=resolver, progress=None)
    run_dir = Path(plan["run_dir"])
    assert transport.calls == []
    assert not (run_dir / "cells").exists()
    assert read_json(run_dir / "manifest.json")["not_run"] == plan["not_run"]
    write_json(run_dir / "grading" / "grading.json", {"seed": 42})
    summary = score(run_dir)
    assert summary["ranked"] == []
    assert all(
        any(f"{arm} (not run: vendor terms)" in note for note in summary["caveats"])
        for arm in GEMINI
    )


def test_gate_status_is_validated_and_permission_cannot_change_in_place(tmp_path):
    profile = load_profiles(["gemini.search"])["gemini.search"]
    doc = deepcopy(profile.raw)
    for state in ("allowed", "granted"):
        doc["terms_gate"]["status"] = state
        assert parse_profile(doc, "fixture").runnable
    doc["terms_gate"]["status"] = "typo"
    with pytest.raises(InsightError, match="terms_gate.status"):
        parse_profile(doc, "fixture")

    arms = ["gemini.search"]
    pending = plan_run(SET_ID, arms=arms, question_ids=["Q01"], state_root=tmp_path)
    run(pending, progress=None)
    directory = tmp_path / "profiles"
    write_json(directory / "_shared.json", load_shared().raw)
    doc["terms_gate"]["status"] = "pending"
    doc["terms_gate"]["note"] += " Updated terms contact."
    write_json(directory / "gemini.search.json", doc)
    edited = plan_run(
        SET_ID, arms=arms, question_ids=["Q01"], state_root=tmp_path, profile_dir=directory
    )
    assert edited["not_run"] != pending["not_run"]
    transport = Transport()
    assert run(edited, transport=transport, progress=None)["not_run"] == edited["not_run"]
    assert transport.calls == []

    doc["terms_gate"]["status"] = "granted"
    write_json(directory / "gemini.search.json", doc)
    plan = plan_run(
        SET_ID,
        arms=arms,
        question_ids=["Q01"],
        state_root=tmp_path,
        profile_dir=directory,
    )
    with pytest.raises(InsightError, match="profile gemini.search changed"):
        run(plan, transport=Transport(), progress=None)


def _anthropic_stream(reason, *, model="claude-opus-5-5", searches=2):
    events = [
        {
            "type": "message_start",
            "message": {
                "id": "message_1",
                "model": model,
                "role": "assistant",
                "content": [],
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 1,
                    "cache_read_input_tokens": 25,
                },
            },
        },
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {
                "type": "server_tool_use",
                "id": "tool_1",
                "name": "web_search",
                "input": {},
            },
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {
                "type": "input_json_delta",
                "partial_json": '{"query":"synthetic"}',
            },
        },
        {"type": "content_block_stop", "index": 0},
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "text", "text": "", "citations": []},
        },
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "text_delta", "text": "Synthetic answer."},
        },
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {
                "type": "citations_delta",
                "citation": {
                    "type": "web_search_result_location",
                    "url": "https://source.example/report",
                    "encrypted_index": "opaque",
                },
            },
        },
        {"type": "content_block_stop", "index": 1},
        {
            "type": "message_delta",
            "delta": {"stop_reason": reason},
            "usage": {
                "output_tokens": 40,
                "server_tool_use": {
                    "web_search_requests": searches,
                    "web_fetch_requests": 1,
                },
            },
        },
        {"type": "message_stop"},
    ]
    return "\r\n\r\n".join("data: " + json.dumps(event) for event in events)


def test_messages_stream_uses_tools_and_replays_paused_content_unchanged():
    transport = Transport(
        _anthropic_stream("pause_turn"), _anthropic_stream("end_turn", searches=1)
    )
    result = _execute(
        "claude-native.research", _resolver(SEW_ANTHROPIC_API_KEY=KEY), transport
    )
    assert result["status"] == "ok"
    assert transport.calls[0][:3] == (
        "POST",
        "https://api.anthropic.com/v1/messages",
        {"x-api-key": KEY, "anthropic-version": "2026-10-21"},
    )
    first, second = [call[3] for call in transport.calls]
    assert first["stream"] is True and first["output_config"] == {"effort": "high"}
    assert (
        first["model"] == "claude-opus-5-5"
        and "fallbacks" not in first
        and "thinking" not in first
    )
    assert first["tools"] == [
        {
            "type": "web_search_20260318",
            "name": "web_search",
            "max_uses": 20,
            "response_inclusion": "excluded",
        },
        {
            "type": "web_fetch_20260318",
            "name": "web_fetch",
            "max_uses": 20,
            "response_inclusion": "excluded",
            "citations": {"enabled": True},
            "max_content_tokens": 30000,
        },
    ]
    assert second["messages"] == [
        *first["messages"],
        {"role": "assistant", "content": result["paused_responses"][0]["content"]},
    ]
    assert result["response"]["content"][0]["input"] == {"query": "synthetic"}
    assert (
        result["response"]["content"][1]["citations"][0]["encrypted_index"] == "opaque"
    )
    assert result["resumes"] == 1 and result["stop_reason"] == "end_turn"
    assert result["tool_counts"] == {"searches": 3, "fetches": 2}
    assert (
        result["usage"]["input_tokens"] == 200
        and result["usage"]["output_tokens"] == 80
    )
    assert result["cost"]["basis"] == "computed_list" and result["cost"]["usd"] > 0.03
    assert KEY not in json.dumps(result)


def test_messages_resume_cap_and_refusal():
    arm = "claude-native.research.sonnet"
    resolver = _resolver(SEW_ANTHROPIC_API_KEY=KEY)
    pause = _anthropic_stream("pause_turn", model="claude-sonnet-5-5")
    transport = Transport(*([pause] * 6))
    capped = _execute(arm, resolver, transport)
    assert len(transport.calls) == 6 and capped["resumes"] == 5
    assert capped["status"] == "failed" and capped["error_class"] == "pause_turn_limit"
    assert capped["response"] is None and len(capped["paused_responses"]) == 6
    assert capped["tool_counts"]["searches"] == 12
    refused = _execute(
        arm,
        resolver,
        Transport(_anthropic_stream("refusal", model="claude-sonnet-5-5")),
    )
    assert refused["status"] == "failed" and refused["stop_reason"] == "refusal"
    mismatched = _execute(arm, resolver, Transport(_anthropic_stream("end_turn")))
    assert (
        mismatched["status"] == "failed"
        and mismatched["error_class"] == "unexpected_model"
    )


def test_messages_resume_timeout_preserves_the_last_pause():
    class ResumeTimeout(Transport):
        def request(self, *args, **kwargs):
            if self.calls:
                raise TimeoutError("continuation timed out")
            return super().request(*args, **kwargs)

    result = _execute(
        "claude-native.research",
        _resolver(SEW_ANTHROPIC_API_KEY=KEY),
        ResumeTimeout(_anthropic_stream("pause_turn")),
    )
    assert result["status"] == result["error_class"] == "timeout"
    assert result["resumes"] == 1
    assert result["response"] is None and result["stop_reason"] is None
    assert [turn["stop_reason"] for turn in result["paused_responses"]] == ["pause_turn"]


def test_claude_native_api_key_mode_keeps_default_tools(tmp_path):
    config = HarnessRunConfig(harness_id="claude-code", provider_id="native", task_id="Q01")
    args = prepare_arm_spawn(config, tmp_path, {}, harness_auth="api-key").harness_args
    assert args[args.index("--tools") + 1] == "WebSearch,WebFetch,Read"


@pytest.mark.parametrize("missing_meter", [False, True])
def test_harnesses_run_the_brief_with_isolated_config_and_metering(
    monkeypatch, missing_meter
):
    monkeypatch.setenv("SEW_HARNESS_LIVE", "1")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "unrelated-auth")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://unrelated.example")

    def spawn(argv, *, prompt, cwd, env, protocol, **_):
        assert str(cwd) == env["HOME"]
        assert QUESTION["text"] in prompt and "2026-12-04" in prompt
        assert "ANTHROPIC_AUTH_TOKEN" not in env and "OPENAI_BASE_URL" not in env
        if protocol.harness_id == "codex":
            assert env["CODEX_API_KEY"] == KEY and "-c" not in argv
            assert {"--ephemeral", "--json", "gpt-6.2-sol"} <= set(argv)
            ini = tomllib.loads((Path(env["CODEX_HOME"]) / "config.toml").read_text())
            assert (
                ini["web_search"] == "live"
                and ini["model_reasoning_effort"] == "medium"
            )
            assert ini["tools"]["web_search"]["context_size"] == "high"
            events = [
                {"type": phase, "item": {"id": "search_1", "type": "web_search"}}
                for phase in ("item.started", "item.completed")
            ] + [
                {
                    "type": "item.completed",
                    "item": {
                        "id": "search_2",
                        "type": "web_search",
                        "action": {"type": "open_page"},
                    },
                },
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": "Synthetic result."},
                },
                {
                    "type": "turn.completed",
                    "usage": {
                        "input_tokens": 300_000 if missing_meter else 1000,
                        "output_tokens": 100,
                    },
                },
            ]
        else:
            assert (
                env["ANTHROPIC_API_KEY"] == KEY
                and env["CLAUDE_CODE_MAX_WEB_SEARCHES_PER_SESSION"] == "20"
            )
            for flag, value in {
                "--max-turns": "40",
                "--max-budget-usd": "2.0",
                "--output-format": "json",
                "--tools": "WebSearch,WebFetch",
            }.items():
                assert argv[argv.index(flag) + 1] == value
            if missing_meter:
                return live_harness.ProcessOutcome(timed_out=True)
            events = [
                {
                    "type": "sew.raw_stdout",
                    "text": json.dumps(
                        [
                            {
                                "type": "assistant",
                                "message": {
                                    "content": [
                                        {
                                            "type": "tool_use",
                                            "id": "a",
                                            "name": "WebSearch",
                                        },
                                        {
                                            "type": "tool_use",
                                            "id": "b",
                                            "name": "WebFetch",
                                        },
                                    ]
                                },
                            },
                            {
                                "type": "result",
                                "subtype": "success",
                                "result": f"Synthetic result {KEY}.",
                                "num_turns": 3,
                                "total_cost_usd": 0.22,
                                "usage": {"output_tokens": 10},
                            },
                        ]
                    ),
                }
            ]
        return live_harness.ProcessOutcome(
            events=[{"event": event} for event in events], exit_code=0
        )

    monkeypatch.setattr(live_harness, "spawn_and_capture", spawn)
    resolver = _resolver(SEW_OPENAI_API_KEY=KEY, SEW_ANTHROPIC_API_KEY=KEY)
    codex = _execute("codex-native.search", resolver)
    claude = _execute("claude-native.search", resolver)
    if missing_meter:
        assert codex["status"] == "ok"
        assert codex["cost"]["basis"] == "estimate"
        assert codex["cost"]["reason"].endswith(
            "long_context_rate_requires_per_request_usage"
        )
        assert claude["status"] == "timeout"
        assert claude["cost"]["usd"] == 2.0 and claude["cost"]["basis"] == "estimate"
        assert (
            load_profiles(["claude-native.search"])[
                "claude-native.search"
            ].reservation_usd
            == 2.0
        )
        return
    assert codex["status"] == claude["status"] == "ok"
    assert codex["kind"] == claude["kind"] == "answer"
    assert codex["response"] == "Synthetic result."
    assert (
        codex["tool_counts"] == {"searches": 1, "fetches": 1, "turns": 1}
        and codex["context_size"] == "high"
    )
    assert (
        codex["cost"]["usd"] == pytest.approx(0.013)
        and codex["cost"]["search_proxy_usd"] == 0.01
    )
    assert (
        codex["cost"]["tool_price_source"]
        == "https://developers.openai.com/api/docs/pricing"
    )
    assert claude["tool_counts"] == {"searches": 1, "fetches": 1, "turns": 3}
    assert claude["cost"] == {"usd": 0.22, "basis": "measured", "credits": 0.0}
    assert claude["auth"] == codex["auth"] == "api-key"
    assert KEY not in json.dumps(claude)


@pytest.mark.parametrize("arm", ["claude-native.research.cli", "codex-native.research"])
@pytest.mark.parametrize("mode", ["broker", "account"])
def test_cli_subscription_research_skips_key_resolution(
    monkeypatch, tmp_path, arm, mode
):
    from sew import broker_auth

    class NoKeys:
        def resolve(self, _):
            raise AssertionError("subscription requested an API key")

    monkeypatch.setenv("SEW_HARNESS_LIVE", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SEW_CLAUDE_BROKER_PROVIDER", "fixture-provider")
    for name in (
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
    ):
        monkeypatch.setenv(name, "unrelated")
    monkeypatch.setattr(
        broker_auth, "claude_code_env", lambda *_, **__: {"ANTHROPIC_AUTH_TOKEN": KEY}
    )
    monkeypatch.setattr(
        broker_auth,
        "codex_home_auth",
        lambda home, _: write_json(
            home / "auth.json", {"tokens": {"access_token": KEY}}
        ),
    )

    def spawn(argv, *, prompt, env, protocol, limits, **_):
        assert "Use at most 24 turns, 15 web searches and 20 page fetches" in prompt
        assert all(
            name not in env
            for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY")
        )
        if protocol.harness_id == "claude-code":
            assert "--bare" not in argv
            assert env.get("ANTHROPIC_AUTH_TOKEN") == (
                KEY if mode == "broker" else None
            )
            if mode == "account":
                assert env["HOME"] == str(tmp_path)
            events = [
                {
                    "type": "result",
                    "subtype": "success",
                    "result": "Synthetic fact.",
                    "total_cost_usd": 0.42,
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                }
            ]
        else:
            assert argv[1:3] == ["--search", "exec"]
            assert {"--max-turns", "--max-searches", "--max-fetches"}.isdisjoint(argv)
            assert limits.timeout_seconds == 1200
            assert limits.max_provider_calls is None and limits.max_total_tokens is None
            ini = tomllib.loads((Path(env["CODEX_HOME"]) / "config.toml").read_text())
            assert ini["model_reasoning_effort"] == "high"
            assert ini["tools"]["web_search"] == {"context_size": "high"}
            assert (Path(env["CODEX_HOME"]) / "auth.json").is_file() == (
                mode == "broker"
            )
            events = [
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": "Synthetic fact."},
                },
                {
                    "type": "turn.completed",
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                },
            ]
        return live_harness.ProcessOutcome(
            events=[{"event": event} for event in events], exit_code=0
        )

    monkeypatch.setattr(live_harness, "spawn_and_capture", spawn)
    plan = plan_run(
        SET_ID,
        arms=[arm],
        question_ids=["Q01"],
        state_root=tmp_path,
        max_usd=0,
        arm_cap_multiplier=1.3,
        harness_auth=mode,
    )
    assert plan["arm_caps_usd"] == {arm: 0.0}
    result = run(plan, resolver=NoKeys(), sleep=lambda _: None, progress=None)
    run_dir = Path(result["run_dir"])
    cell = read_json(run_dir / "cells" / "Q01" / f"{arm}.json")
    assert read_json(run_dir / "manifest.json")["profiles"][arm]["harness_auth"] == mode
    assert result["spent_usd_total"] == 0
    assert result["claude_calls_by_provider"] == (
        {"fixture-provider": 1}
        if mode == "broker" and arm == "claude-native.research.cli"
        else {}
    )
    assert cell["status"] == "ok"
    assert cell["auth"] == cell["cost"]["basis"] == "subscription"
    assert cell["cost"]["usd"] == 0 and cell["usage"]["output"] == 5
    assert cell["budget"]["timeout_s"] == 1200
    if arm == "codex-native.research":
        assert cell["budget"] == {
            "max_turns": 24,
            "max_searches": 15,
            "max_fetches": 20,
            "timeout_s": 1200,
        }
        assert cell["budget_enforcement"] == {
            "max_turns": "advisory",
            "max_searches": "advisory",
            "max_fetches": "advisory",
            "timeout_s": "enforced",
        }
        assert cell["tool_counts"]["turns"] == 1
    else:
        assert cell["budget_enforcement"] == {
            "max_turns": "enforced", "max_searches": "advisory",
            "max_fetches": "advisory", "timeout_s": "enforced",
        }
    missing = _execute(arm, _resolver(), harness_auth="api-key")
    assert (missing["auth"], missing["error_class"]) == (
        "api-key",
        "missing_credential",
    )


def test_interrupted_subscription_research_keeps_zero_cost_on_resume(
    monkeypatch, tmp_path
):
    from sew.insight import native

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    arm = "claude-native.research.cli"
    plan = plan_run(
        SET_ID,
        arms=[arm],
        question_ids=["Q01"],
        state_root=tmp_path,
        max_usd=0,
        arm_cap_multiplier=1.3,
        harness_auth="account",
    )
    monkeypatch.setattr(native, "harness_cell", interrupt)
    with pytest.raises(KeyboardInterrupt):
        run(plan, progress=None)

    def collect(profile, record, **kwargs):
        archived = list(Path(plan["run_dir"]).glob("cell-history/Q01/*/*.json"))
        assert len(archived) == 1
        assert read_json(archived[0])["error_class"] == "interrupted_submission"
        assert not (Path(plan["run_dir"]) / "cells" / "Q01" / f"{arm}.json").exists()
        return {**record, "status": "ok"}

    monkeypatch.setattr(native, "harness_cell", collect)
    result = run(plan, progress=None)
    run_dir = Path(result["run_dir"])
    cell = read_json(run_dir / "cells" / "Q01" / f"{arm}.json")
    assert cell["status"] == "ok"
    assert result["archived_interrupted_cells"] == 1
    assert cell["auth"] == cell["cost"]["basis"] == "subscription"
    assert cell["cost"]["usd"] == result["spent_usd_total"] == 0
    assert "pending" not in read_json(run_dir / "ledger.json")


def test_grok_research_parses_final_messages_cites_and_meters(monkeypatch, tmp_path):
    from sew.insight.answers import render

    class NoKeys:
        def resolve(self, _):
            raise AssertionError("Grok requested an API key")

    monkeypatch.setenv("SEW_HARNESS_LIVE", "1")
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "login"))
    monkeypatch.setenv("XAI_API_KEY", "unrelated")
    source = "https://example.test/source"

    def spawn(argv, *, cwd, env, prompt, **_):
        assert argv[0] == "grok" and env["GROK_HOME"] == str(tmp_path / "login")
        assert "XAI_API_KEY" not in env and "--no-subagents" in argv
        assert {
            "streaming-messages-json",
            "grok-4.6",
            "--always-approve",
            "--no-auto-update",
        } <= set(argv)
        prompt_file = Path(argv[argv.index("--prompt-file") + 1])
        assert (
            prompt == ""
            and prompt_file.parent == cwd
            and QUESTION["text"] in prompt_file.read_text()
        )
        events = [
            {
                "type": "message_start",
                "message": {
                    "model": "grok-4.6-resolved",
                    "usage": {"input_tokens": 3},
                },
            },
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {
                    "type": "server_tool_use",
                    "id": "tool_1",
                    "name": "web_search",
                },
            },
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use"},
                "usage": {"output_tokens": 2},
            },
            {"type": "message_stop"},
            {
                "type": "message_start",
                "message": {
                    "model": "grok-4.6-resolved",
                    "usage": {"input_tokens": 7},
                },
            },
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {
                    "type": "text_delta",
                    "text": f"Synthetic fact [[1]]({source}).",
                },
            },
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 4},
            },
            {"type": "message_stop"},
        ]
        return live_harness.ProcessOutcome(
            events=[{"event": event} for event in events], exit_code=0
        )

    monkeypatch.setattr(live_harness, "spawn_and_capture", spawn)
    cell = _execute("grok-native.research", NoKeys())
    assert cell["status"] == "ok" and cell["model"] == "grok-4.6-resolved"
    assert (
        cell["cited_urls"] == [source] and render(cell).render["citations_mapped"] == 1
    )
    assert cell["tool_counts"] == {"searches": 1, "fetches": 0, "turns": 2}
    assert cell["usage"] == {"input_tokens": 10, "output_tokens": 6}
    assert cell["budget_enforcement"] == {
        "max_turns": "enforced", "max_searches": "advisory",
        "max_fetches": "advisory", "timeout_s": "enforced",
    }
    assert cell["tools_enabled"] == ["web_search", "web_fetch"]
    assert cell["auth"] == cell["cost"]["basis"] == "subscription"


@pytest.mark.parametrize("input_tokens", [1000, 300_000])
def test_responses_requests_share_the_research_brief_and_keep_raw_citations(
    input_tokens,
):
    citation = {
        "type": "url_citation",
        "url": "https://source.example/report",
        "start_index": 0,
        "end_index": 9,
    }
    final = {
        "id": "response_123",
        "status": "completed",
        "output": [
            {
                "type": "web_search_call",
                "status": "completed",
                "action": {
                    "type": "search",
                    "sources": [{"url": citation["url"]}],
                },
            },
            {
                "type": "message",
                "content": [
                    {
                        "type": "output_text",
                        "text": "Synthesis.",
                        "annotations": [citation],
                    }
                ],
            },
        ],
        "usage": {"input_tokens": input_tokens, "output_tokens": 100},
    }
    openai = Transport({"id": "response_123", "status": "queued"}, final)
    xai = Transport({**final, "server_side_tool_usage": {"web_search": 2}})
    resolver = _resolver(SEW_OPENAI_API_KEY=KEY, SEW_XAI_API_KEY=KEY)
    openai_cell = _execute("openai-responses.research", resolver, openai)
    xai_cell = _execute("xai-grok.research", resolver, xai)
    assert openai_cell["status"] == xai_cell["status"] == "ok"
    assert [call[:2] for call in openai.calls] == [
        ("POST", "https://api.openai.com/v1/responses"),
        ("GET", "https://api.openai.com/v1/responses/response_123"),
    ]
    openai_body, xai_body = openai.calls[0][3], xai.calls[0][3]
    assert openai_body["model"] == "gpt-6.3-astra" and openai_body["background"]
    assert openai_body["tools"] == [
        {"type": "web_search", "search_context_size": "high"}
    ]
    assert (
        openai_body["input"] == xai_body["input"]
        and "2026-12-04" in openai_body["input"]
    )
    assert (
        openai_body["include"]
        == xai_body["include"]
        == ["web_search_call.action.sources"]
    )
    assert xai_body["max_turns"] == 10 and xai_body["model"] == "grok-4.7"
    assert xai_body["tools"] == [{"type": "web_search"}]
    assert openai_cell["response"] == final and openai_cell["url_citations"] == [
        citation
    ]
    assert xai_cell["tool_counts"]["searches"] == 2 and xai_cell[
        "server_side_tool_usage"
    ] == {"web_search": 2}
    if input_tokens > 272_000:
        assert openai_cell["cost"]["basis"] == "estimate"
        assert openai_cell["cost"]["reason"].endswith(
            "long_context_rate_requires_per_request_usage"
        )
    else:
        assert openai_cell["cost"]["usd"] == pytest.approx(0.022)


@pytest.mark.parametrize(
    ("failure", "status", "error_class", "basis"),
    [
        (None, "timeout", "timeout", "estimate"),
        (503, "failed", "http_503", "estimate"),
        (429, "rate_limited", "http_429", "none"),
    ],
)
def test_xai_retries_only_rejected_submissions_and_settles_spend(
    tmp_path, failure, status, error_class, basis
):
    class FailingTransport(Transport):
        def request(self, method, url, *, timeout_seconds, **kwargs):
            self.calls.append((method, timeout_seconds))
            if failure is None:
                raise TimeoutError("response lost")
            return HttpResponse(failure, {"error": "provider error"})

    arm = "xai-grok.research"
    plan = plan_run(SET_ID, arms=[arm], question_ids=["Q01"], state_root=tmp_path)
    transport = FailingTransport()
    run(plan, transport=transport, resolver=_resolver(SEW_XAI_API_KEY=KEY),
        sleep=lambda _: None, progress=None)
    attempts = 4 if failure == 429 else 1
    assert transport.calls == [("POST", 1200)] * attempts
    run_dir = Path(plan["run_dir"])
    cell = read_json(run_dir / "cells" / "Q01" / f"{arm}.json")
    assert (cell["status"], cell["error_class"]) == (status, error_class)
    usd = plan["profiles"][arm].est_cost_usd if basis == "estimate" else 0.0
    cost = cell["cost"]
    assert (cost["basis"], cost["usd"], cost["credits"]) == (basis, usd, 0.0)
    assert cell.get("uncertain_submission", False) is (basis == "estimate")
    assert cell["retries"] == [
        {"request": "submit", "attempt": attempt, "reason": "http_429"}
        for attempt in range(2, attempts + 1)
    ]
    assert read_json(run_dir / "ledger.json")["spent"] == {arm: usd}


def test_gemini_profile_shapes_and_list_price():
    profiles = load_profiles(list(GEMINI))
    for profile in profiles.values():
        values = placeholders(QUESTION, profile, load_shared(), RUN_DATE)
        assert request_body(profile, QUESTION, values)["input"].endswith("2026-12-04.")
        assert not profile.runnable and profile.credential == "gemini"
        assert profile.raw["cost_model"]["grounding_usd_per_query"] == 0.014
        assert not profile.raw["cost_model"]["free_allowance_applied"]
    deep, max_arm, carbon, flash = (profiles[arm] for arm in GEMINI)
    assert deep.params["agent"] == "deep-research-preview-04-2026"
    assert max_arm.params["agent"] == "deep-research-max-preview-04-2026"
    assert (
        deep.params["background"]
        and deep.params["store"]
        and deep.timeout_seconds == 3900
    )
    assert carbon.params["model"] == "gemini-4-carbon"
    assert flash.params["model"] == "gemini-3.8-flash" and flash.kind == "answer"
    assert carbon.timeout_seconds == flash.timeout_seconds == 1200
    assert flash.params["tools"] == [{"type": "google_search"}, {"type": "url_context"}]
    doc = deepcopy(flash.raw)
    doc["terms_gate"]["status"] = "granted"
    response = {
        "usage": {
            "total_input_tokens": 1000,
            "total_output_tokens": 100,
            "total_thought_tokens": 20,
        },
        "steps": [
            {
                "type": "google_search_call",
                "arguments": {"queries": ["alpha", " beta ", "beta", ""]},
            }
        ],
    }
    resolver = _resolver(SEW_GEMINI_API_KEY=KEY)
    profile = parse_profile(doc, "fixture")
    for day, expected in [(RUN_DATE, 0.0292), (date(2027, 1, 1), 0.0304)]:
        cell = _execute(
            flash.arm_id, resolver, Transport(response), profile=profile, run_date=day
        )
        assert cell["cost"]["basis"] == "list (queries counted)" and cell["cost"][
            "usd"
        ] == pytest.approx(expected)


def test_gemini_platform_switch_uses_cloud_shape_and_bearer_auth(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "synthetic-project")
    doc = deepcopy(load_profiles(["gemini.search"])["gemini.search"].raw)
    doc["terms_gate"]["status"] = "granted"
    doc["platform"] = "gemini-platform"
    profile = parse_profile(doc, "fixture")
    transport = Transport({
        "modelVersion": "gemini-3.8-flash",
        "candidates": [{"content": {"parts": [{"text": "Synthesis."}]}}],
    })
    result = _execute(
        profile.arm_id,
        _resolver(SEW_GEMINI_PLATFORM_ACCESS_TOKEN=KEY),
        transport,
        profile=profile,
    )
    method, url, headers, body = transport.calls[0]
    assert method == "POST" and url == (
        "https://aiplatform.googleapis.com/v1/projects/synthetic-project/locations/global/"
        "publishers/google/models/gemini-3.8-flash:generateContent"
    )
    assert headers == {"Authorization": f"Bearer {KEY}"}
    assert body["tools"] == [{"googleSearch": {}}, {"urlContext": {}}]
    assert body["contents"][0]["parts"][0]["text"].endswith("2026-12-04.")
    assert result["status"] == "ok" and KEY not in json.dumps(result)


@pytest.mark.parametrize("project", [None, "INVALID"])
def test_missing_or_malformed_cloud_project_costs_zero(monkeypatch, project):
    if project is None:
        monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    else:
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", project)
    doc = deepcopy(load_profiles(["gemini.search"])["gemini.search"].raw)
    doc["terms_gate"]["status"] = "granted"
    doc["platform"] = "gemini-platform"
    profile = parse_profile(doc, "fixture")
    transport = Transport()
    result = _execute(profile.arm_id, _resolver(), transport, profile=profile)
    assert result["status"] == "unavailable"
    assert result["error_class"] == "gemini_project_unavailable"
    assert result["cost"] == {"usd": 0.0, "basis": "none", "credits": 0.0}
    assert not transport.calls


def test_permitted_gemini_agent_polls_without_resubmitting_and_prices_known_model():
    arm = "gemini.research"
    doc = deepcopy(load_profiles([arm])[arm].raw)
    doc["terms_gate"]["status"] = "granted"
    response = {
        "id": "interaction_123",
        "status": "completed",
        "model": "gemini-4-carbon",
        "steps": [
            {"type": "google_search_call", "arguments": {"queries": ["synthetic"]}},
            {"type": "model_output", "content": [{"type": "text", "text": "Synthesis."}]},
        ],
        "usage": {
            "total_input_tokens": 900,
            "total_output_tokens": 100,
        },
    }
    transport = Transport({"id": "interaction_123", "status": "in_progress"}, response)
    cell = _execute(
        arm,
        _resolver(SEW_GEMINI_API_KEY=KEY),
        transport,
        profile=parse_profile(doc, "fixture"),
    )
    assert [call[0] for call in transport.calls] == ["POST", "GET"]
    assert transport.calls[1][1].endswith("/interactions/interaction_123")
    assert cell["status"] == "ok" and cell["response"] == response
    assert cell["cost"]["basis"] == "list (queries counted)"
    assert cell["cost"]["usd"] == pytest.approx(0.0196)
    assert cell["cost"]["price_as_of"] == "2026-12-11"


def test_permitted_gemini_search_prices_and_reprices_the_smoke_usage_block(tmp_path):
    arm = "gemini.search"
    doc = deepcopy(load_profiles([arm])[arm].raw)
    doc["terms_gate"]["status"] = "granted"
    response = {
        "status": "completed",
        "model": "gemini-3.8-flash",
        "steps": [
            {"type": "google_search_call"},
            {"type": "model_output", "content": [{"type": "text", "text": "Answer."}]},
        ],
        "usage": {
            "total_input_tokens": 3_236,
            "total_cached_tokens": 127_193,
            "total_output_tokens": 3_459,
            "total_thought_tokens": 6_058,
            "total_tool_use_tokens": 166_060,
            "grounding_tool_count": [{"type": "google_search", "count": 8}],
        },
    }
    cell = _execute(
        arm,
        _resolver(SEW_GEMINI_API_KEY=KEY),
        Transport(response),
        profile=parse_profile(doc, "fixture"),
    )
    tokens = 3_236 * 0.75 + 127_193 * 0.075 + (3_459 + 6_058) * 3.75
    assert cell["cost"]["basis"] == "list (queries counted)"
    assert cell["cost"]["usd"] == pytest.approx(tokens / 1e6 + 8 * 0.014)
    assert cell["cost"]["price_as_of"] == "2026-12-12"
    assert cell["tool_counts"]["searches"] == 8
    assert cell["cost"]["tool_counts"]["searches"] == 8
    assert cell["cost"]["billed_calls"] == 1
    assert cell["cost"]["usage"][0]["response"]["usage"] == response["usage"]

    write_json(tmp_path / "manifest.json", {
        "run_id": "smoke",
        "run_date": RUN_DATE.isoformat(),
        "profiles": {arm: {"profile": doc}},
    })
    cell_dir = tmp_path / "cells" / arm
    cell_dir.mkdir(parents=True)
    # New cells can reprice even when the full response did not fit on disk.
    write_json(cell_dir / "Q01.json", {**cell, "response": {"_truncated": "..."}})
    write_json(cell_dir / "Q02.json", {
        **cell, "question_id": "Q02",
        "cost": {"basis": "computed_list", "usd": cell["cost"]["usd"]},
    })
    table = load_price_table()
    table = replace(table, vendors={
        **table.vendors,
        "gemini": {**table.vendors["gemini"], "usd_per_request": {"google_search": 0.02}},
    })
    result = reprice(tmp_path, table=table)
    assert len(result["cells"]) == 2
    for row in result["cells"]:
        assert row["stored_usd"] == cell["cost"]["usd"]
        assert row["cost"]["usd"] == pytest.approx(tokens / 1e6 + 8 * 0.02)
        assert row["cost"]["tool_counts"] == {"searches": 8}


SMOKE_TOKENS_USD = (3_236 * 0.75 + 127_193 * 0.075 + (3_459 + 6_058) * 3.75) / 1e6


def _smoke_response(counter):
    """The Gemini smoke response: a search step without query text, and its usage."""
    usage = {
        "total_input_tokens": 3_236,
        "total_cached_tokens": 127_193,
        "total_output_tokens": 3_459,
        "total_thought_tokens": 6_058,
        "total_tool_use_tokens": 166_060,
    }
    if counter is not None:
        usage["grounding_tool_count"] = counter
    return {
        "status": "completed",
        "model": "gemini-3.8-flash",
        "steps": [
            {"type": "google_search_call"},
            {"type": "model_output", "content": [{"type": "text", "text": "Answer."}]},
        ],
        "usage": usage,
    }


def _smoke_cell_and_repriced(tmp_path, response, *, edit_receipt=None):
    arm = "gemini.search"
    doc = deepcopy(load_profiles([arm])[arm].raw)
    doc["terms_gate"]["status"] = "granted"
    profile = parse_profile(doc, "fixture")
    cell = _execute(
        arm, _resolver(SEW_GEMINI_API_KEY=KEY), Transport(response), profile=profile
    )
    write_json(tmp_path / "manifest.json", {
        "run_id": "smoke-count",
        "run_date": RUN_DATE.isoformat(),
        "profiles": {arm: {"profile": doc}},
    })
    stored = deepcopy(cell)
    if edit_receipt:
        edit_receipt(stored["cost"]["usage"][0]["response"])
    write_json(tmp_path / "cells" / arm / "Q01.json", stored)
    [row] = reprice(tmp_path)["cells"]
    return profile, cell, row


def test_gemini_search_step_without_a_count_is_unknown_not_zero(tmp_path):
    profile, cell, row = _smoke_cell_and_repriced(tmp_path, _smoke_response(None))
    # Zero searches would book list price, about $0.048, under the $0.12 estimate.
    assert profile.est_cost_usd == pytest.approx(0.12)
    assert SMOKE_TOKENS_USD < profile.est_cost_usd
    for cost in (cell["cost"], row["cost"]):
        assert cost["basis"] == "estimate"
        assert cost["usd"] == pytest.approx(profile.est_cost_usd)
        assert "searches" not in cost.get("tool_counts", {})
    assert "searches" not in cell["tool_counts"]


def test_gemini_receipt_that_booked_zero_for_an_unnamed_search_reprices_to_the_floor(
    tmp_path,
):
    def booked_zero(evidence):
        evidence["grounding_query_count"] = 0  # What the earlier extraction wrote.

    profile, _, row = _smoke_cell_and_repriced(
        tmp_path, _smoke_response(None), edit_receipt=booked_zero
    )
    assert row["cost"]["basis"] == "estimate"
    assert row["cost"]["usd"] == pytest.approx(profile.est_cost_usd)


def test_gemini_explicit_zero_search_count_still_prices_at_list(tmp_path):
    response = _smoke_response([{"type": "google_search", "count": 0}])
    _, cell, row = _smoke_cell_and_repriced(tmp_path, response)
    for cost in (cell["cost"], row["cost"]):
        assert cost["basis"] == "list (queries counted)"
        assert cost["tool_counts"] == {"searches": 0}
        assert cost["usd"] == pytest.approx(SMOKE_TOKENS_USD)


@pytest.mark.parametrize(
    ("steps", "searches", "basis", "usd"),
    [
        (["url_context_result"], 0, "list (queries counted)", 0.75),
        (["url_context_result", "google_search_call"], 12, "estimate", 0.168),
        ([], 0, "estimate", 0.12),
    ],
)
def test_gemini_prices_rendered_tools_with_legacy_repricing(
    tmp_path, steps, searches, basis, usd
):
    arm = "gemini.search"
    doc = deepcopy(load_profiles([arm])[arm].raw)
    doc["terms_gate"]["status"] = "granted"
    doc["params"]["tools"] = [{"type": "google_search"}]
    doc["freshness_overlay"] = {"tools": [*doc["params"]["tools"], {"type": "url_context"}]}
    profile = parse_profile(doc, "fixture")
    question = {**QUESTION, "freshness_days": 30}
    response = {
        "status": "completed",
        "steps": [{"type": step} for step in steps],
        "usage": {
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "total_tool_use_tokens": 1_000_000,
            "grounding_tool_count": [{"type": "google_search", "count": searches}],
        },
    }
    transport = Transport(response)
    cell = execute_cell(
        profile,
        question,
        values=placeholders(question, profile, load_shared(), RUN_DATE),
        transport=transport,
        resolver=_resolver(SEW_GEMINI_API_KEY=KEY),
        study_date=RUN_DATE,
    )
    cost = cell["cost"]
    assert transport.calls[0][3]["tools"] == doc["freshness_overlay"]["tools"]
    assert cost["usage"][0]["request"]["url_context_enabled"] is True
    assert cost["basis"] == basis
    assert cost["usd"] == pytest.approx(usd)

    write_json(tmp_path / "manifest.json", {
        "run_id": "rendered-tools",
        "run_date": RUN_DATE.isoformat(),
        "profiles": {arm: {"profile": doc}},
    })
    cells = tmp_path / "cells" / arm
    write_json(cells / "current.json", cell)
    old_receipt = deepcopy(cell)
    del old_receipt["cost"]["usage"][0]["request"]["url_context_enabled"]
    del old_receipt["cost"]["usage"][0]["response"]["interaction_tools"]
    write_json(cells / "old-receipt.json", old_receipt)
    write_json(cells / "old-response.json", {
        **cell, "cost": {"basis": "computed_list", "usd": usd},
    })
    rows = reprice(tmp_path)["cells"]
    assert len(rows) == 3
    for row in rows:
        assert row["cost"]["basis"] == basis
        assert row["cost"]["usd"] == pytest.approx(usd)


@pytest.mark.parametrize(
    ("steps", "usage", "usd"),
    [
        (
            ["google_search_call"],
            {"total_input_tokens": -10, "total_output_tokens": 50_000,
             "grounding_tool_count": [{"type": "google_search", "count": 8}]},
            0.2995,
        ),
        (
            ["url_context_result"],
            {"total_input_tokens": 10, "total_cached_tokens": "bad",
             "total_output_tokens": 50_000, "total_tool_use_tokens": 1_000_000,
             "grounding_tool_count": []},
            0.9375,
        ),
    ],
)
def test_gemini_malformed_counter_keeps_known_live_and_repriced_charges(
    tmp_path, steps, usage, usd
):
    arm = "gemini.search"
    doc = deepcopy(load_profiles([arm])[arm].raw)
    doc["terms_gate"]["status"] = "granted"
    doc["params"]["tools"] = [{"type": "google_search"}, {"type": "url_context"}]
    profile = parse_profile(doc, "fixture")
    response = {
        "status": "completed",
        "steps": [{"type": step} for step in steps],
        "usage": usage,
    }
    cell = execute_cell(
        profile,
        QUESTION,
        values=placeholders(QUESTION, profile, load_shared(), RUN_DATE),
        transport=Transport(response),
        resolver=_resolver(SEW_GEMINI_API_KEY=KEY),
        study_date=RUN_DATE,
    )
    write_json(tmp_path / "manifest.json", {
        "run_id": "malformed-counter",
        "run_date": RUN_DATE.isoformat(),
        "profiles": {arm: {"profile": doc}},
    })
    write_json(tmp_path / "cells" / arm / "current.json", cell)
    [repriced] = reprice(tmp_path)["cells"]
    for cost in (cell["cost"], repriced["cost"]):
        assert cost["basis"] == "estimate"
        assert cost["usd"] == pytest.approx(usd)


@pytest.mark.parametrize(
    "counter",
    [
        {"google_search": 12, "google_maps": "bad"},
        [
            {"type": "google_search", "count": 5},
            {"type": "google_maps", "count": "bad"},
            {"type": "google_search", "count": 7},
        ],
        [{"type": "google_search", "count": 12}, None],
        [None, {"type": "google_search", "count": 12}, "bad", 3],
    ],
)
def test_gemini_mixed_grounding_counter_keeps_live_and_repriced_search_fees(
    tmp_path, counter
):
    arm = "gemini.search"
    doc = deepcopy(load_profiles([arm])[arm].raw)
    doc["terms_gate"]["status"] = "granted"
    response = {
        "steps": [
            {"type": "google_search_call", "arguments": {"queries": ["alpha", "beta"]}}
        ],
        "usage": {
            "total_input_tokens": 1000,
            "total_output_tokens": 100,
            "grounding_tool_count": counter,
        },
    }
    profile = parse_profile(doc, "fixture")
    cell = _execute(arm, _resolver(SEW_GEMINI_API_KEY=KEY), Transport(response), profile=profile)
    assert cell["tool_counts"] == {"unique_queries": 2, "searches": 12}
    write_json(tmp_path / "manifest.json", {
        "run_id": "mixed-grounding-counter",
        "run_date": RUN_DATE.isoformat(),
        "profiles": {arm: {"profile": doc}},
    })
    write_json(tmp_path / "cells" / arm / "current.json", cell)
    [repriced] = reprice(tmp_path)["cells"]
    for cost in (cell["cost"], repriced["cost"]):
        assert cost["basis"] == "list (queries counted)"
        assert cost["tool_counts"] == {"searches": 12}
        assert cost["usd"] == pytest.approx(0.001125 + 12 * 0.014)


@pytest.mark.parametrize(
    ("counter", "queries", "searches"),
    [
        ([{"count": 8}], ["alpha", "beta"], 2),
        ([{"count": 8}], [], None),
        ([], ["alpha"], 0),
        ([{"type": "google_maps", "count": 1}], ["alpha"], 0),
    ],
)
def test_gemini_live_grounding_count_validation(counter, queries, searches):
    arm = "gemini.search"
    doc = deepcopy(load_profiles([arm])[arm].raw)
    doc["terms_gate"]["status"] = "granted"
    response = {
        "steps": [{"type": "google_search_call", "arguments": {"queries": queries}}],
        "usage": {
            "total_input_tokens": 1000,
            "total_output_tokens": 100,
            "grounding_tool_count": counter,
        },
    }
    profile = parse_profile(doc, "fixture")
    cell = _execute(arm, _resolver(SEW_GEMINI_API_KEY=KEY), Transport(response), profile=profile)
    cost = cell["cost"]
    assert cost.get("tool_counts", {}).get("searches") == searches
    assert cell["tool_counts"].get("searches") == searches
    if searches is None:
        assert cost["basis"] == "estimate" and cost["usd"] == profile.est_cost_usd
    else:
        assert cost["basis"] == "list (queries counted)"
        assert cost["usd"] == pytest.approx(0.001125 + searches * 0.014)


def test_gemini_cloud_rejects_a_negative_prompt_before_adding_tool_tokens(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "synthetic-project")
    arm = "gemini.search"
    doc = deepcopy(load_profiles([arm])[arm].raw)
    doc["terms_gate"]["status"] = "granted"
    doc["platform"] = "gemini-platform"
    response = {
        "modelVersion": "gemini-3.8-flash",
        "candidates": [{
            "content": {"parts": [{"text": "Answer."}]},
            "groundingMetadata": {"webSearchQueries": ["alpha"]},
        }],
        "usageMetadata": {
            "promptTokenCount": -1,
            "toolUsePromptTokenCount": 10,
            "cachedContentTokenCount": 5,
            "candidatesTokenCount": 1,
        },
    }
    profile = parse_profile(doc, "fixture")
    cell = _execute(
        arm, _resolver(SEW_GEMINI_PLATFORM_ACCESS_TOKEN=KEY), Transport(response), profile=profile
    )
    cost = cell["cost"]
    assert cost["basis"] == "estimate" and cost["usd"] == profile.est_cost_usd
    assert cost["tool_counts"] == {"searches": 1}
    assert cost["usage"][0]["response"]["usageMetadata"] == response["usageMetadata"]


@pytest.mark.parametrize(
    ("run_date", "cached_rate"), [(date(2026, 12, 31), 0.075), (date(2027, 1, 1), 0.15)]
)
def test_gemini_settlement_and_reprice_use_study_date_with_november_control(
    tmp_path, run_date, cached_rate
):
    arm = "gemini.search"
    doc = deepcopy(load_profiles([arm])[arm].raw)
    doc["terms_gate"]["status"] = "granted"
    directory = tmp_path / "profiles"
    write_json(directory / "_shared.json", load_shared().raw)
    write_json(directory / f"{arm}.json", doc)
    write_json(directory / "brave.search.json", load_profiles(["brave.search"])["brave.search"].raw)
    frozen = Path(__file__).resolve().parents[1] / "config/insight/profiles@2026-11"
    plan = plan_run(
        SET_ID,
        arms=[arm, "brave.search"],
        question_ids=["Q01"],
        state_root=tmp_path,
        profile_dir=directory,
        baseline_profile_dir=frozen,
        today=run_date,
    )
    assert "brave.search.nov26" in plan["profiles"]
    assert plan["baseline_date"] == date(2026, 11, 11)
    response = {
        "status": "completed",
        "usage": {
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "total_cached_tokens": 1_000_000,
            "grounding_tool_count": [{"type": "google_search", "count": 0}],
        },
    }
    transport = Transport(*(
        response if arm_id == arm else {"results": []} for arm_id in plan["profiles"]
    ))
    run(
        plan,
        resolver=_resolver(SEW_GEMINI_API_KEY=KEY, SEW_BRAVE_API_KEY=KEY),
        transport=transport,
        sleep=lambda _: None,
        progress=None,
    )
    run_dir = Path(plan["run_dir"])
    cell = read_json(run_dir / "cells" / "Q01" / f"{arm}.json")
    assert cell["cost"]["basis"] == "list (queries counted)"
    assert cell["cost"]["usd"] == pytest.approx(cached_rate)
    repriced = next(row for row in reprice(run_dir)["cells"] if row["arm_id"] == arm)
    assert repriced["cost"]["usd"] == pytest.approx(cached_rate)


def test_codex_whitespace_last_message_cannot_be_stored_as_a_successful_answer(
    monkeypatch,
):
    from sew.insight.answers import render

    def spawn(argv, **_):
        output = Path(argv[argv.index("--output-last-message") + 1])
        output.write_text(" \n", encoding="utf-8")
        return live_harness.ProcessOutcome(
            events=[
                {
                    "event": {
                        "type": "item.completed",
                        "item": {"type": "agent_message", "text": "Synthetic answer."},
                    }
                }
            ],
            exit_code=0,
        )

    monkeypatch.setenv("SEW_HARNESS_LIVE", "1")
    monkeypatch.setattr(live_harness, "spawn_and_capture", spawn)
    cell = _execute("codex-native.research", _resolver(), harness_auth="account")
    assert cell["status"] == "ok" and render(cell).answer_text == "Synthetic answer."


def test_grok_citations_without_text_do_not_count_as_an_answer(monkeypatch, tmp_path):
    def spawn(*_, **__):
        events = [
            {"type": "message_start", "message": {"model": "fixture-model"}},
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {
                    "type": "text",
                    "text": " ",
                    "citations": [{"url": "https://example.test/source"}],
                },
            },
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
            {"type": "message_stop"},
        ]
        return live_harness.ProcessOutcome(
            events=[{"event": event} for event in events], exit_code=0
        )

    monkeypatch.setenv("SEW_HARNESS_LIVE", "1")
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    monkeypatch.setattr(live_harness, "spawn_and_capture", spawn)
    cell = _execute("grok-native.research", _resolver(), harness_auth="account")
    assert (cell["status"], cell["cited_urls"]) == ("empty", [])


def _grok_whole_cell(monkeypatch, tmp_path, events, *, exit_code=0):
    monkeypatch.setenv("SEW_HARNESS_LIVE", "1")
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    monkeypatch.setattr(
        live_harness,
        "spawn_and_capture",
        lambda *_, **__: live_harness.ProcessOutcome(
            events=[{"event": event} for event in events], exit_code=exit_code
        ),
    )
    return _execute("grok-native.research", _resolver(), harness_auth="account")


def _grok_init(tools=("search_tool", "use_tool", "web_search", "web_fetch")):
    return {
        "type": "system",
        "subtype": "init",
        "model": "grok-4.6",
        "apiKeySource": "oauth",
        "tools": list(tools),
    }


def _grok_usage(input_tokens, output_tokens):
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }


def _grok_result(**fields):
    return {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "num_turns": 1,
        "stop_reason": "end_turn",
        **fields,
    }


def test_grok_whole_message_run_without_tools_is_an_answer(monkeypatch, tmp_path):
    events = [
        _grok_init(),
        {
            "type": "assistant",
            "message": {
                "model": "grok-4.6",
                "content": [{"type": "text", "text": "Synthetic answer."}],
                "stop_reason": "end_turn",
                "usage": _grok_usage(11, 5),
            },
        },
        _grok_result(
            result="Synthetic answer.",
            usage={**_grok_usage(11, 5), "server_tool_use": {"web_search_requests": 0}},
            # The served model is keyed with a -build suffix; it is not the cell's model
            # and not a mismatch.
            modelUsage={"grok-4.6-build": _grok_usage(11, 5)},
        ),
    ]
    cell = _grok_whole_cell(monkeypatch, tmp_path, events)
    assert (cell["status"], cell["error_class"]) == ("ok", None)
    assert cell["response"] == "Synthetic answer." and cell["model"] == "grok-4.6"
    assert cell["reported_models"] == ["grok-4.6"]
    assert cell["request"]["body"]["model"] == "grok-4.6"
    assert cell["tool_counts"] == {"searches": 0, "fetches": 0, "turns": 1}
    # The result's usage repeats the turn's usage; it must not be added on top.
    assert cell["usage"] == {
        "input_tokens": 11,
        "output_tokens": 5,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }
    assert cell["stop_reason"] == "end_turn"


def test_grok_whole_message_run_counts_tools_and_drops_thinking(monkeypatch, tmp_path):
    source = "https://example.com/page"
    events = [
        _grok_init(),
        {
            "type": "assistant",
            "message": {
                "model": "grok-4.6",
                "content": [
                    {"type": "text", "text": "Let me look this up."},
                    {
                        "type": "server_tool_use",
                        "id": "srvtoolu_1",
                        "name": "web_search",
                        "input": {"query": "synthetic query"},
                    },
                    {
                        "type": "web_search_tool_result",
                        "tool_use_id": "srvtoolu_1",
                        "content": [
                            {
                                "type": "web_search_result",
                                "url": source,
                                "title": "Synthetic page",
                            }
                        ],
                    },
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "web_fetch",
                        "input": {"url": source},
                    },
                ],
                "stop_reason": "tool_use",
                "usage": _grok_usage(20, 8),
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_1",
                        "content": "Synthetic page body.",
                        "is_error": False,
                    }
                ]
            },
        },
        {
            "type": "assistant",
            "message": {
                "model": "grok-4.6",
                "content": [
                    {"type": "thinking", "thinking": "private synthetic reasoning"},
                    {"type": "text", "text": f"Synthetic fact [[1]]({source})."},
                ],
                "stop_reason": "end_turn",
                "usage": _grok_usage(30, 12),
            },
        },
        _grok_result(
            num_turns=2,
            result="Synthetic fact.",
            usage={
                **_grok_usage(50, 20),
                "server_tool_use": {"web_search_requests": 1},
            },
        ),
    ]
    cell = _grok_whole_cell(monkeypatch, tmp_path, events)
    assert (cell["status"], cell["error_class"]) == ("ok", None)
    assert cell["response"] == f"Synthetic fact [[1]]({source})."
    assert "private synthetic reasoning" not in json.dumps(cell["response"])
    assert cell["tool_counts"] == {"searches": 1, "fetches": 1, "turns": 2}
    assert cell["usage"]["input_tokens"] == 50
    assert cell["usage"]["output_tokens"] == 20
    assert cell["cited_urls"] == [source]


def test_grok_result_error_fails_the_cell_as_harness_failed(monkeypatch, tmp_path):
    events = [
        _grok_init(),
        {
            "type": "assistant",
            "message": {
                "model": "grok-4.6",
                "content": [{"type": "text", "text": "Partial synthetic text."}],
                "stop_reason": "end_turn",
            },
        },
        _grok_result(is_error=True, result="Partial synthetic text."),
    ]
    cell = _grok_whole_cell(monkeypatch, tmp_path, events)
    assert (cell["status"], cell["error_class"]) == ("failed", "harness_failed")
    events[-1] = _grok_result(subtype="error_max_turns", num_turns=3)
    cell = _grok_whole_cell(monkeypatch, tmp_path, events)
    assert (cell["status"], cell["error_class"]) == ("failed", "harness_failed")


def test_grok_result_text_is_the_answer_only_when_no_message_has_one(
    monkeypatch, tmp_path
):
    events = [
        _grok_init(),
        {
            "type": "assistant",
            "message": {"model": "grok-4.6", "content": [], "stop_reason": "end_turn"},
        },
        _grok_result(result="Synthetic result text.", usage=_grok_usage(4, 2)),
    ]
    cell = _grok_whole_cell(monkeypatch, tmp_path, events)
    assert cell["status"] == "ok" and cell["response"] == "Synthetic result text."
    # With no per-turn usage, the result's usage is the only record of tokens.
    assert cell["usage"]["input_tokens"] == 4


def test_grok_listed_tools_are_not_calls_but_a_foreign_call_is_isolation_failure(
    monkeypatch, tmp_path
):
    def run(extra_blocks):
        events = [
            _grok_init(),
            {
                "type": "assistant",
                "message": {
                    "model": "grok-4.6",
                    "content": [
                        *extra_blocks,
                        {"type": "text", "text": "Synthetic answer."},
                    ],
                    "stop_reason": "end_turn",
                },
            },
            _grok_result(),
        ]
        return _grok_whole_cell(monkeypatch, tmp_path, events)

    cell = run([])  # search_tool and use_tool are only listed in the init event
    assert (cell["status"], cell["error_class"]) == ("ok", None)
    cell = run([{"type": "tool_use", "id": "toolu_9", "name": "use_tool"}])
    assert (cell["status"], cell["error_class"]) == (
        "failed",
        "harness_capture_or_isolation",
    )


def test_grok_stream_with_both_forms_reads_whole_messages_only(monkeypatch, tmp_path):
    events = [
        {"type": "message_start", "message": {"model": "stream-model", "usage": {"input_tokens": 9}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Streamed text."}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 3}},
        {"type": "message_stop"},
        {
            "type": "assistant",
            "message": {
                "model": "grok-4.6",
                "content": [
                    {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search"},
                    {"type": "text", "text": "Whole text."},
                ],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 9, "output_tokens": 3},
            },
        },
        _grok_result(usage={"input_tokens": 9, "output_tokens": 3}),
    ]
    cell = _grok_whole_cell(monkeypatch, tmp_path, events)
    assert cell["status"] == "ok" and cell["response"] == "Whole text."
    assert cell["model"] == "grok-4.6"
    assert cell["tool_counts"] == {"searches": 1, "fetches": 0, "turns": 1}
    assert cell["usage"] == {"input_tokens": 9, "output_tokens": 3}
    assert len(cell["request_usage"]) == 1


def test_grok_request_usage_survives_cell_round_trip(monkeypatch, tmp_path):
    from sew.insight.receipts import read_cell, save_cell
    from sew.insight.run import write_json

    events = [
        {
            "type": "message_start",
            "message": {
                "model": "grok-4.6",
                "usage": {
                    "input_tokens": 100_000,
                    "cache_read_input_tokens": 99_000,
                    "cache_creation_input_tokens": 1000,
                },
            },
        },
        {"type": "message_delta", "usage": {"output_tokens": 4}},
        {
            "type": "message_delta",
            "usage": {
                "output_tokens": 8,
                "output_tokens_details": {"reasoning_tokens": 3},
            },
        },
        {"type": "message_stop"},
        _grok_result(
            result="Synthetic answer.", usage={"cache_creation_input_tokens": 1000}
        ),
    ]
    cell = _grok_whole_cell(monkeypatch, tmp_path, events)
    path = tmp_path / "cell.json"
    save_cell(path, cell, write_json)
    saved = read_cell(path)
    assert saved["usage"] == {
        "input_tokens": 100_000,
        "cache_read_input_tokens": 99_000,
        "cache_creation_input_tokens": 1000,
        "output_tokens": 8,
    }
    assert saved["request_usage"] == [
        {
            "prompt_tokens": 200_000,
            "tokens_in": 200_000,
            "tokens_cached": 99_000,
            "tokens_cache_write": 1000,
            "tokens_out": 8,
            "reasoning_tokens": 3,
        }
    ]


def _grok_search_step(call_id):
    return {
        "type": "tool_use",
        "id": call_id,
        "name": "Web search:",
        "input": {"variant": "WebSearch", "backend": True},
    }


def _grok_step_result(call_id, action):
    content = {"id": call_id, "status": "completed"}
    if action is not None:
        content["action"] = action
    return {
        "type": "user",
        "message": {
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": call_id,
                    "content": json.dumps(content),
                }
            ]
        },
    }


def _grok_assistant(blocks, stop_reason="tool_use"):
    return {
        "type": "assistant",
        "message": {
            "model": "grok-4.6",
            "content": blocks,
            "stop_reason": stop_reason,
        },
    }


def _grok_answer():
    return _grok_assistant(
        [{"type": "text", "text": "Synthetic answer."}], stop_reason="end_turn"
    )


def test_grok_search_backend_page_reads_count_as_fetches(monkeypatch, tmp_path):
    page = {"type": "open_page", "url": "https://example.com/page"}
    events = [
        _grok_init(),
        _grok_assistant(
            [
                {
                    "type": "server_tool_use",
                    "id": "ws_s_call-1-0",
                    "name": "web_search",
                    "input": {"query": "synthetic query"},
                },
                {
                    "type": "server_tool_use",
                    "id": "ws_s_call-1-1",
                    "name": "web_search",
                    "input": {"query": "another synthetic query"},
                },
                _grok_search_step("ws_s_call-1-2"),
            ]
        ),
        _grok_step_result("ws_s_call-1-2", page),
        _grok_assistant([_grok_search_step("ws_s_call-1-3")]),
        _grok_step_result("ws_s_call-1-3", page),
        _grok_assistant([_grok_search_step("ws_s_call-1-4")]),
        _grok_step_result("ws_s_call-1-4", page),
        _grok_answer(),
        _grok_result(
            num_turns=1,
            usage={"server_tool_use": {"web_search_requests": 2}},
        ),
    ]
    cell = _grok_whole_cell(monkeypatch, tmp_path, events)
    assert (cell["status"], cell["error_class"]) == ("ok", None)
    assert cell["tool_counts"] == {"searches": 2, "fetches": 3, "turns": 1}


def test_grok_search_step_without_an_open_page_result_counts_as_a_search(
    monkeypatch, tmp_path
):
    events = [
        _grok_init(),
        _grok_assistant(
            [
                _grok_search_step("ws_s_call-2-0"),
                _grok_search_step("ws_s_call-2-1"),
                _grok_search_step("ws_s_call-2-2"),
                _grok_search_step("ws_s_call-2-3"),
            ]
        ),
        _grok_step_result("ws_s_call-2-0", {"type": "search", "query": "q"}),
        _grok_step_result("ws_s_call-2-1", None),
        # ws_s_call-2-2 never gets a result; ws_s_call-2-3's result is not JSON.
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "ws_s_call-2-3",
                        "content": "not json",
                    }
                ]
            },
        },
        _grok_answer(),
        _grok_result(num_turns=2),
    ]
    cell = _grok_whole_cell(monkeypatch, tmp_path, events)
    assert (cell["status"], cell["error_class"]) == ("ok", None)
    assert cell["tool_counts"] == {"searches": 4, "fetches": 0, "turns": 2}


def test_grok_turns_come_from_num_turns_not_assistant_events(monkeypatch, tmp_path):
    events = [
        _grok_init(),
        *[
            _grok_assistant([{"type": "text", "text": f"Step {n}."}])
            for n in range(3)
        ],
        _grok_answer(),
        _grok_result(num_turns=1),
    ]
    cell = _grok_whole_cell(monkeypatch, tmp_path, events)
    assert cell["status"] == "ok"
    assert cell["tool_counts"]["turns"] == 1


def test_grok_turns_fall_back_to_assistant_events_without_a_reported_count(
    monkeypatch, tmp_path
):
    events = [
        _grok_init(),
        _grok_assistant([{"type": "text", "text": "Step."}]),
        _grok_assistant([{"type": "text", "text": "Step."}]),
        _grok_answer(),
    ]
    cell = _grok_whole_cell(monkeypatch, tmp_path, events)
    assert cell["tool_counts"]["turns"] == 3
    # A result with no integer num_turns does not replace the count either.
    events.append(_grok_result(num_turns="3"))
    cell = _grok_whole_cell(monkeypatch, tmp_path, events)
    assert cell["tool_counts"]["turns"] == 3


def test_grok_other_tools_still_trip_isolation_beside_search_steps(
    monkeypatch, tmp_path
):
    events = [
        _grok_init(),
        _grok_assistant(
            [
                _grok_search_step("ws_s_call-3-0"),
                {"type": "tool_use", "id": "toolu_5", "name": "bash", "input": {}},
            ]
        ),
        _grok_step_result("ws_s_call-3-0", {"type": "open_page"}),
        _grok_answer(),
        _grok_result(num_turns=1),
    ]
    cell = _grok_whole_cell(monkeypatch, tmp_path, events)
    assert (cell["status"], cell["error_class"]) == (
        "failed",
        "harness_capture_or_isolation",
    )


def _grok_tool_run(monkeypatch, tmp_path, blocks):
    events = [
        _grok_init(),
        _grok_assistant(blocks),
        _grok_answer(),
        _grok_result(num_turns=2),
    ]
    return _grok_whole_cell(monkeypatch, tmp_path, events)


def _grok_web_block(name="web_search"):
    return {
        "type": "server_tool_use",
        "id": f"srv_{name}",
        "name": name,
        "input": {"query": "synthetic query"},
    }


def test_grok_tool_catalog_lookup_is_harness_meta(monkeypatch, tmp_path):
    lookup = {
        "type": "tool_use",
        "id": "toolu_meta",
        "name": "Search_Tool",
        "input": {"query": "synthetic phrase", "limit": 5},
    }
    base = _grok_tool_run(monkeypatch, tmp_path, [_grok_web_block()])
    cell = _grok_tool_run(monkeypatch, tmp_path, [_grok_web_block(), lookup])
    assert (cell["status"], cell["error_class"]) == ("ok", None)
    assert cell["tool_counts"] == base["tool_counts"]
    assert cell["harness_meta_calls"] == {"search_tool": 1}
    assert "foreign_tools" not in cell
    assert "harness_meta_calls" not in base


def test_grok_use_tool_naming_a_web_tool_counts_as_that_tool(monkeypatch, tmp_path):
    for field in ("name", "tool_name", "tool"):
        cell = _grok_tool_run(
            monkeypatch,
            tmp_path,
            [
                {
                    "type": "tool_use",
                    "id": "toolu_u",
                    "name": "use_tool",
                    "input": {field: "web_fetch"},
                }
            ],
        )
        assert (cell["status"], cell["error_class"]) == ("ok", None)
        assert cell["tool_counts"]["fetches"] == 1
        assert cell["tool_counts"]["searches"] == 0
        assert "foreign_tools" not in cell
    cell = _grok_tool_run(
        monkeypatch,
        tmp_path,
        [
            {
                "type": "tool_use",
                "id": "toolu_v",
                "name": "use_tool",
                "input": {"name": "WebSearch"},
            }
        ],
    )
    assert cell["status"] == "ok"
    assert cell["tool_counts"]["searches"] == 1


def test_grok_use_tool_naming_a_foreign_tool_fails_isolation_and_names_it(
    monkeypatch, tmp_path
):
    cell = _grok_tool_run(
        monkeypatch,
        tmp_path,
        [
            {
                "type": "tool_use",
                "id": "toolu_w",
                "name": "use_tool",
                "input": {"name": "bash", "arguments": {}},
            }
        ],
    )
    assert (cell["status"], cell["error_class"]) == (
        "failed",
        "harness_capture_or_isolation",
    )
    assert cell["foreign_tools"] == ["bash"]


def test_grok_use_tool_with_an_unreadable_input_is_foreign_as_use_tool(
    monkeypatch, tmp_path
):
    for tool_input in (None, {}, {"name": 3}, {"name": " "}, "web_fetch"):
        cell = _grok_tool_run(
            monkeypatch,
            tmp_path,
            [{"type": "tool_use", "id": "toolu_x", "name": "use_tool", "input": tool_input}],
        )
        assert cell["error_class"] == "harness_capture_or_isolation"
        assert cell["foreign_tools"] == ["use_tool"]


def test_grok_direct_foreign_tool_is_named_sorted_and_meta_is_kept(
    monkeypatch, tmp_path
):
    cell = _grok_tool_run(
        monkeypatch,
        tmp_path,
        [
            {"type": "tool_use", "id": "toolu_y", "name": "bash", "input": {}},
            {"type": "tool_use", "id": "toolu_z", "name": "Read", "input": {}},
            {"type": "tool_use", "id": "toolu_m", "name": "search_tool", "input": {}},
            _grok_web_block("web_fetch"),
        ],
    )
    assert (cell["status"], cell["error_class"]) == (
        "failed",
        "harness_capture_or_isolation",
    )
    assert cell["foreign_tools"] == ["bash", "read"]
    assert cell["harness_meta_calls"] == {"search_tool": 1}


def test_grok_protocol_accepts_whole_message_events():
    from sew.insight.grok import _MessagesProtocol

    protocol = _MessagesProtocol()
    assert all(protocol.is_ready({"type": kind}) for kind in ("system", "assistant", "message_start"))
    assert all(protocol.is_output({"type": kind}) for kind in ("assistant", "content_block_delta"))
    assert not protocol.is_output({"type": "system"})


def test_cli_receipt_preserves_requested_and_reported_model_ids(monkeypatch):
    def spawn(*_, **__):
        events = [
            {"type": "assistant", "message": {"model": "fixture-serving-id"}},
            {"type": "result", "subtype": "success", "result": "Synthetic answer."},
        ]
        return live_harness.ProcessOutcome(
            events=[{"event": event} for event in events], exit_code=0
        )

    monkeypatch.setenv("SEW_HARNESS_LIVE", "1")
    monkeypatch.setattr(live_harness, "spawn_and_capture", spawn)
    cell = _execute("claude-native.research.cli", _resolver(), harness_auth="account")
    assert cell["request"]["body"]["model"] == "claude-opus-5-5"
    assert cell["reported_models"] == ["fixture-serving-id"]


def test_public_cli_cell_omits_raw_events_and_response():
    from sew.insight.publish import sanitize_cell

    cell = {
        "auth": "subscription",
        "harness_events": [{"trace": "synthetic-private"}],
        "response": "synthetic-private",
    }
    public = sanitize_cell(cell)
    assert "synthetic-private" not in json.dumps(public)
    assert public["harness_event_count"] == 1


@pytest.mark.parametrize("arm", ["claude-native.research.cli", "codex-native.research", "grok-native.research"])
def test_subscription_spawn_failure_has_no_cost(monkeypatch, tmp_path, arm):
    monkeypatch.setenv("SEW_HARNESS_LIVE", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "login"))
    monkeypatch.setattr(
        live_harness, "spawn_and_capture",
        lambda *a, **kw: live_harness.ProcessOutcome(spawn_error="fixture missing executable"),
    )
    cell = _execute(arm, _resolver(), harness_auth="account")
    assert cell["error_class"] == "harness_spawn_error"
    assert cell["cost"]["basis"] == "none"


def test_documented_codex_comparison_matches_spawn_prompts(monkeypatch, tmp_path):
    guide = Path(__file__).resolve().parents[1] / "docs/insight-bench/provider-best-practices.md"
    table = guide.read_text().split("| Search (`EXTRACTOR_BRIEF`) | Research (`RESEARCH_BRIEF`) |\n", 1)[1]
    rows = [row.strip("|").split("|") for row in table.split("\n\n", 1)[0].splitlines()[1:]]
    documented = [[cell.strip() for cell in column if cell.strip()] for column in zip(*rows)]
    prompts = []

    def spawn(*args, prompt, **kwargs):
        prompts.append([line for line in prompt.splitlines() if line])
        return live_harness.ProcessOutcome(exit_code=0)

    monkeypatch.setenv("SEW_HARNESS_LIVE", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(live_harness, "spawn_and_capture", spawn)
    for arm in ("codex-native.search", "codex-native.research"):
        _execute(arm, _resolver(), harness_auth="account")
    assert prompts == documented


def test_grok_usage_falls_back_after_zero_usage_and_keeps_turn_tool_totals():
    from sew.insight.grok import _receipt

    turn = _grok_answer()
    turn["message"]["content"].insert(0, {"type": "text", "text": None})
    turn["message"]["usage"] = {
        "input_tokens": 0,
        "output_tokens": None,
        "server_tool_use": {"web_fetch_requests": 2},
    }
    answer, _, _, observed, *_ = _receipt([turn])
    assert answer and observed["fetches"] == 2
    _, _, usage, observed, *_ = _receipt([
        turn,
        {"type": "result", "subtype": "success", "usage": {
            "input_tokens": 12, "output_tokens": 5,
            "server_tool_use": {"web_fetch_requests": 2},
        }},
    ])
    assert usage == {"input_tokens": 12, "output_tokens": 5}
    assert observed["fetches"] == 2


def test_grok_keeps_foreign_tool_observations_and_ignores_bad_result_ids():
    from sew.insight.grok import _receipt

    answer, _, _, _, counts, _, _, meta, _ = _receipt(
        [
            _grok_assistant([_grok_search_step("shared")]),
            _grok_step_result("shared", {"type": "open_page"}),
            _grok_assistant(
                [
                    {"type": "tool_use", "id": "shared", "name": "bash", "input": {}},
                    {**_grok_search_step("foreign"), "name": "bash"},
                    {"type": "tool_use", "id": "meta", "name": "search_tool"},
                ]
            ),
            _grok_assistant(
                [
                    {"type": "tool_use", "id": "meta", "name": "search_tool"},
                    {
                        "type": "tool_use",
                        "id": "wrapped",
                        "name": "use_tool",
                        "input": {"name": "web_search", "tool_name": "bash"},
                    },
                ]
            ),
            _grok_step_result(["bad"], {"type": "open_page"}),
            _grok_answer(),
        ]
    )
    assert answer
    assert counts == {"bash": 2, "web_fetch": 1, "use_tool": 1}
    assert meta == {"search_tool": 1}


def test_grok_stream_assembles_tool_input_fragments():
    from sew.insight.grok import _receipt

    _, _, _, _, counts, *_ = _receipt([
        {"type": "message_start", "message": {}},
        {"type": "content_block_start", "index": 0,
         "content_block": {"type": "tool_use", "name": "use_tool", "input": {}}},
        *({"type": "content_block_delta", "index": 0,
           "delta": {"type": "input_json_delta", "partial_json": fragment}}
          for fragment in ('{"name": ', '"web_fetch"}')),
        {"type": "message_stop"},
    ])
    assert counts == {"web_fetch": 1}


def test_grok_stream_drops_tool_fragments_after_message_stop():
    from sew.insight.grok import _receipt

    _, _, _, _, counts, *_ = _receipt([
        {"type": "message_start", "message": {}},
        {"type": "content_block_start", "index": 1,
         "content_block": {"type": "tool_use", "name": "use_tool"}},
        {"type": "content_block_delta", "index": 1,
         "delta": {"type": "input_json_delta", "partial_json": '{"name":"web_fetch"}'}},
        {"type": "message_stop"},
        {"type": "content_block_start", "index": 0,
         "content_block": {"type": "tool_use", "name": "web_search"}},
        {"type": "message_stop"},
    ])
    assert counts == {"web_fetch": 1, "web_search": 1}
