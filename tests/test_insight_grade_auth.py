import hashlib
import json
import threading
from collections import Counter

import pytest

from sew import broker_auth, cli, host, judge_transport
from sew.insight import grade
from sew.insight.catalog import InsightSet
from sew.insight.run import read_json, write_json
from sew.judge_transport import ClaudeUsageLimit, JudgeTransportError
from sew.live_harness import ProcessOutcome

_AUTH_ERROR = "harness_auth_failed: fixture refused the credential"
_CLAIMS = (
    "The storage queue retains failed jobs.",
    "The storage queue retains active jobs.",
)


def _stage(payload):
    if payload["response_contract"] == {"ok": True}:
        return "probe"
    if "sources" in payload:
        return "extract"
    return {
        grade.EQUIVALENT: "clusters",
        grade.VERIFY: "verify",
        grade.VALUE: "judge",
    }[payload["instructions"]]


class FakeTransport:
    def __init__(
        self, respond, *, model_id="fixture", harness_auth="account", **options
    ):
        self.respond = respond
        self.harness_id = options.get("harness_id", "claude-code")
        self.model_id = model_id
        self.harness_auth = harness_auth
        self.auth_source = harness_auth
        self.claude_broker_provider = options.get("claude_broker_provider")
        self.broker_provider = self.claude_broker_provider

    def __call__(self, payload):
        self.broker_provider = self.claude_broker_provider
        stage = _stage(payload)
        self.respond(self, stage, payload)
        if stage == "probe":
            return {"ok": True}
        if stage == "extract":
            return {
                "claims": [
                    {"text": text, "quote": text, "source": 1} for text in _CLAIMS
                ]
            }
        if stage == "clusters":
            return {"same": dict.fromkeys(payload["response_contract"]["same"], 0)}
        if stage == "verify":
            return {
                "supported": dict.fromkeys(payload["response_contract"]["supported"], 1)
            }
        return {
            "value": {
                label: {"score": 2, "reason": "Specific design detail."}
                for label in payload["response_contract"]["value"]
            }
        }


@pytest.fixture
def grading_case(tmp_path, monkeypatch):
    def make(respond, *, questions=1, **options):
        rows = tuple(
            {"id": f"Q{i}", "text": f"Question {i}?"} for i in range(questions)
        )
        iset = InsightSet("fixture", "Synthetic grading", "fixture-digest", "", rows)
        write_json(
            tmp_path / "manifest.json",
            {
                "set_id": iset.set_id,
                "set_sha256": iset.sha256,
                "profiles": {"fixture": {}},
                "run_id": "fixture-run",
            },
        )
        for question in rows:
            qid = question["id"]
            write_json(
                tmp_path / "cells" / qid / "fixture.json",
                {
                    "status": "ok",
                    "kind": "results",
                    "question_id": qid,
                    "arm_id": "fixture",
                    "items": [
                        {
                            "url": f"https://example.test/{qid}",
                            "text": " ".join(_CLAIMS),
                        }
                    ],
                },
            )
        monkeypatch.setattr(grade, "load_set", lambda *_: iset)
        monkeypatch.setattr(grade, "_default_capture", lambda _: " ".join(_CLAIMS) * 10)
        monkeypatch.setattr(
            grade, "candidate_pairs", lambda claims: [(0, 1, 1)] if claims else []
        )
        monkeypatch.setattr(
            cli,
            "HarnessJudgeTransport",
            lambda **kwargs: FakeTransport(respond, **kwargs),
        )
        monkeypatch.setenv(cli.LIVE_ENV, "1")
        command = ["insight", "grade", "--run", str(tmp_path), "--workers", "1"]

        def factory():
            return FakeTransport(respond, **options)

        return command, factory

    return make


def _saved_tree(path):
    return {
        entry.relative_to(path): entry.read_bytes()
        for entry in path.rglob("*")
        if entry.is_file()
    }


@pytest.fixture
def broker_regrade(grading_case, monkeypatch, agent_os_host):
    command, _ = grading_case(None, questions=3)
    monkeypatch.setattr(
        cli, "HarnessJudgeTransport", judge_transport.HarnessJudgeTransport
    )
    command[1] = "regrade"
    return command + [
        "--extraction",
        "extract-v2",
        "--harness-auth",
        "broker",
        "--claude-broker-provider",
        "claude-code",
        "--extractor-model",
        "shared",
        "--judge-model",
        "shared",
        "--auth-failure-threshold",
        "2",
    ]


@pytest.mark.parametrize("failure", ["auth", "usage"])
def test_real_broker_probe_stops_fresh_regrade(
    tmp_path, broker_regrade, monkeypatch, capsys, failure
):
    events = []

    def credential(*args, **kwargs):
        events.append("credential")
        if failure == "auth":
            raise broker_auth.BrokerAuthError("fixture refused the credential")
        return {"ANTHROPIC_AUTH_TOKEN": "fixture-token"}

    def spawn(*args, prompt, **kwargs):
        events.append(_stage(json.loads(prompt.split("\n", 1)[1])))
        return ProcessOutcome(
            exit_code=1, stderr_tail="You've hit your weekly limit · resets 11am (UTC)"
        )

    monkeypatch.setattr(broker_auth, "claude_code_env", credential)
    monkeypatch.setattr(judge_transport, "spawn_and_capture", spawn)
    assert cli.main(broker_regrade) == 2
    output = capsys.readouterr()
    assert not output.out
    (message,) = output.err.splitlines()
    if failure == "auth":
        assert events == ["credential"]
        assert (
            "harness_auth_failed" in message and "Restore the model sign-in" in message
        )
    else:
        assert events == ["credential", "probe"]
        assert "subscription limit reached (resets 11am (UTC))" in message
        assert "Run the same command" in message
    assert "--resume" not in message
    assert not (tmp_path / "grading-extract-v2").exists()


def test_real_broker_skips_probe_retry_and_breaks_grading_auth_streak(
    tmp_path, broker_regrade, monkeypatch, capsys
):
    credentials = []
    launches = []

    def credential(*args, **kwargs):
        credentials.append(kwargs["model_id"])
        if len(credentials) not in (1, 3):
            raise broker_auth.BrokerAuthError("fixture refused the credential")
        return {"ANTHROPIC_AUTH_TOKEN": "fixture-token"}

    def spawn(*args, prompt, **kwargs):
        launches.append(_stage(json.loads(prompt.split("\n", 1)[1])))
        return ProcessOutcome(boot_timed_out=True, timed_out=True)

    monkeypatch.setattr(broker_auth, "claude_code_env", credential)
    monkeypatch.setattr(judge_transport, "spawn_and_capture", spawn)
    assert cli.main(broker_regrade) == 3
    assert launches == ["probe", "extract"]
    # Probe boot timeout, first refusal, grading boot timeout, then two refusals.
    assert credentials == ["shared"] * 5
    assert (tmp_path / "grading-extract-v2/grading.json").is_file()
    output = capsys.readouterr()
    assert not output.out
    assert "2 consecutive harness_auth_failed" in output.err


def test_regrade_auth_abort_instructs_operator_how_to_resume(grading_case, capsys):
    refused = True

    def respond(model, stage, payload):
        if refused and stage == "extract":
            raise JudgeTransportError(_AUTH_ERROR)

    command, _ = grading_case(respond)
    command[1] = "regrade"
    command += [
        "--extraction",
        "extract-v2",
        "--harness-auth",
        "account",
        "--auth-failure-threshold",
        "1",
    ]
    assert cli.main(command) == 3
    assert "Run the same command with --resume" in capsys.readouterr().err

    refused = False
    assert cli.main(command + ["--resume"]) == 0


@pytest.mark.usefixtures("agent_os_host")
@pytest.mark.parametrize("refused_model", ["extractor", "judge"])
def test_broker_preflight_refuses_before_new_or_resumed_work(
    tmp_path, grading_case, refused_model, capsys
):
    refused = False
    calls = []

    def respond(model, stage, payload):
        calls.append((model.model_id, stage))
        if refused and model.model_id == refused_model:
            raise JudgeTransportError(_AUTH_ERROR)

    command, _ = grading_case(respond)
    command += [
        "--harness-auth",
        "broker",
        "--claude-broker-provider",
        "claude-code",
        "--extractor-model",
        "extractor",
        "--judge-model",
        "judge",
    ]
    probes = [("extractor", "probe"), ("judge", "probe")]
    expected = probes[:1] if refused_model == "extractor" else probes
    refused = True
    before = _saved_tree(tmp_path)
    assert cli.main(command) == 2
    assert calls == expected
    assert _saved_tree(tmp_path) == before
    assert not (tmp_path / "grading").exists()
    output = capsys.readouterr()
    assert not output.out
    (message,) = output.err.splitlines()
    assert refused_model in message and "broker provider claude-code" in message
    assert "harness_auth_failed" in message and "Restore the model sign-in" in message

    calls.clear()
    refused = False
    assert cli.main(command) == 0
    assert calls[:2] == probes
    before = _saved_tree(tmp_path)
    calls.clear()
    refused = True
    assert cli.main(command) == 2
    assert calls == expected
    assert _saved_tree(tmp_path) == before


@pytest.mark.usefixtures("agent_os_host")
def test_shared_broker_transport_is_probed_once_without_using_grading_budget(
    grading_case, capsys
):
    seen = []

    def respond(model, stage, payload):
        seen.append(stage)
        if stage == "probe":
            raise JudgeTransportError("fixture non-auth failure")

    command, _ = grading_case(respond)
    command += [
        "--harness-auth",
        "broker",
        "--claude-broker-provider",
        "claude-code",
        "--extractor-model",
        "shared",
        "--judge-model",
        "shared",
        "--max-model-calls",
        "1",
    ]
    assert cli.main(command) == 1
    assert seen == ["probe", "extract"]
    assert '"model_calls": 1' in capsys.readouterr().out


@pytest.mark.parametrize(
    ("reset", "flags", "failures", "expected_code"),
    [
        (None, [], 4, 1),
        (None, [], 6, 3),
        ("success", ["--auth-failure-threshold", "2"], 2, 3),
        ("other failure", ["--auth-failure-threshold", "2"], 2, 3),
    ],
)
def test_auth_abort_counts_only_consecutive_failures(
    grading_case, capsys, reset, flags, failures, expected_code
):
    replies = [_AUTH_ERROR] * failures
    if reset:
        replies = [
            _AUTH_ERROR,
            None if reset == "success" else "fixture failure",
            *replies,
        ]
    seen = []

    def respond(model, stage, payload):
        if stage == "extract":
            error = replies[len(seen)]
            seen.append(error)
            if error:
                raise JudgeTransportError(error)

    command, _ = grading_case(respond, questions=len(replies))
    assert cli.main(command + ["--harness-auth", "account", *flags]) == expected_code
    output = capsys.readouterr()
    if expected_code == 3:
        limit = 2 if flags else 5
        assert seen == replies[: limit + (2 if reset else 0)]
        assert not output.out
        (message,) = output.err.splitlines()
        assert f"{limit} consecutive harness_auth_failed" in message
    else:
        assert seen == replies
        assert not output.err


def test_auth_abort_finishes_in_flight_work(tmp_path, grading_case, monkeypatch):
    both_started = threading.Barrier(2)
    stop_counted = threading.Event()
    calls = []
    meter_call = grade._meter_call

    def signal_after_counting(meter, transport, prices):
        meter_call(meter, transport, prices)
        if getattr(transport, "refused", False):
            stop_counted.set()

    monkeypatch.setattr(grade, "_meter_call", signal_after_counting)

    def respond(model, stage, payload):
        assert stage == "extract"
        question = payload["question"]
        calls.append(question)
        assert question in ("Question 0?", "Question 1?")
        both_started.wait(timeout=5)
        if question == "Question 0?":
            model.refused = True
            raise JudgeTransportError(_AUTH_ERROR)
        assert stop_counted.wait(timeout=5)

    _, transport = grading_case(respond, questions=4)
    with pytest.raises(grade.GradeAuthAbort, match="1 consecutive"):
        grade.grade_run(
            tmp_path,
            extractor=transport,
            judge=transport,
            workers=2,
            auth_failure_threshold=1,
        )
    assert set(calls) == {"Question 0?", "Question 1?"}
    assert not (tmp_path / "grading/extract/Q0/fixture.json").exists()
    assert (tmp_path / "grading/extract/Q1/fixture.json").is_file()


@pytest.mark.parametrize("stage", ["extract", "clusters", "verify", "judge"])
def test_auth_failed_items_have_no_checkpoint_and_are_retried(
    tmp_path, grading_case, stage
):
    refused = True
    seen = Counter()

    def respond(model, current, payload):
        seen[current] += 1
        if refused and current == stage:
            raise JudgeTransportError(_AUTH_ERROR)

    _, transport = grading_case(respond)
    options = dict(extractor=transport, judge=transport, workers=1, progress=None)
    file = {
        "extract": "extract/Q0/fixture.json",
        "clusters": "clusters/Q0.json",
        "verify": f"verify/{hashlib.sha256(b'https://example.test/Q0').hexdigest()[:20]}.json",
        "judge": "judge/Q0.json",
    }[stage]
    output = tmp_path / "grading" / file
    result = grade.grade_run(tmp_path, **options)
    assert len(result["errors"]) == 1 and "harness_auth_failed" in result["errors"][0]
    assert not output.exists()
    assert seen[stage] == 1
    refused = False
    result = grade.grade_run(tmp_path, **options)
    assert not result["errors"]
    assert output.is_file()
    assert seen[stage] == 2
    assert read_json(tmp_path / "grading/grading.json")["incomplete_questions"] == []


def test_auth_failed_corrective_extraction_discards_the_earlier_reply(
    tmp_path, grading_case
):
    def transport(payload):
        if " Retry:" in payload["instructions"]:
            raise JudgeTransportError(_AUTH_ERROR)
        return {"claims": [{"text": _CLAIMS[0], "source": None}]}

    grading_case(None)
    result = grade.grade_run(
        tmp_path,
        extractor=lambda: transport,
        judge=lambda: transport,
        workers=1,
        progress=None,
        extract_mode="per-cell",
    )
    assert result["model_calls"] == 2
    assert "harness_auth_failed" in result["errors"][0]
    assert not list((tmp_path / "grading/extract").rglob("*.json"))


_BROKER = [
    "--harness-auth",
    "broker",
    "--extractor-model",
    "fixture",
    "--judge-model",
    "fixture",
]
_POOL = ["--claude-token-pool", "pool-a"]
_RESET = "2099-01-01T01:00:00+00:00"


def _grade_meta(path):
    return read_json(path / "grading" / "grading.json")


def test_pool_switches_once_for_two_inflight_refusals(
    tmp_path,
    grading_case,
    insight_token_pool,
):
    both_started = threading.Barrier(2)
    calls = Counter()
    limited = True

    def respond(model, stage, payload):
        provider = model.claude_broker_provider
        host.get_host().harness_auth(
            "claude-code", model=model.model_id, provider=provider
        )
        if stage == "extract":
            question = payload["question"]
            calls[provider, question] += 1
            if limited:
                if provider == "provider-a":
                    if question != "Question 0?":
                        both_started.wait(timeout=5)
                        raise ClaudeUsageLimit(_RESET)
                    return
                # The replacement's first call can see the persisted journal entry.
                assert (
                    _grade_meta(tmp_path)["request_identity_history"][0]["trigger"]
                    == "usage_limit"
                )

    command, _ = grading_case(respond, questions=3)
    command += [*_BROKER, *_POOL, "--seed", "7", "--workers", "2"]
    assert cli.main(command) == 0
    assert calls == {
        ("provider-a", "Question 0?"): 1,
        ("provider-a", "Question 1?"): 1,
        ("provider-a", "Question 2?"): 1,
        ("provider-b", "Question 1?"): 1,
        ("provider-b", "Question 2?"): 1,
    }
    assert insight_token_pool.requests == [
        ("fixture", "sew-grade:fixture-run/grading", []),
        ("fixture", "sew-grade:fixture-run/grading", ["provider-a"]),
    ]
    meta = _grade_meta(tmp_path)
    (entry,) = meta["request_identity_history"]
    assert entry["requests"]["extractor"]["broker_provider"] == "provider-a"
    assert entry["replaced_by"] == meta["requests"]
    assert entry["until"] == entry["recorded_at"]
    assert (
        entry["pool"] == "pool-a"
        and entry["consumer"] == "sew-grade:fixture-run/grading"
    )
    counts = meta["grading_cost"]["claude_calls_by_provider"]
    assert counts["provider-a"] == 1 and counts["provider-b"] > 2
    assert {"provider-a", "provider-b"} == set(insight_token_pool.fetches)

    limited = False
    assert (
        cli.main(
            [
                "insight",
                "regrade",
                *command[2:],
                "--extraction",
                "extract-v2",
                "--out",
                "reference",
            ]
        )
        == 0
    )
    switched = _saved_tree(tmp_path / "grading")
    uninterrupted = _saved_tree(tmp_path / "reference")
    assert {
        path: data for path, data in switched.items() if path.name != "grading.json"
    } == {
        path: data
        for path, data in uninterrupted.items()
        if path.name != "grading.json"
    }


def test_pool_switches_at_consecutive_auth_failure_threshold(
    tmp_path,
    grading_case,
    insight_token_pool,
):
    refused = []

    def respond(model, stage, payload):
        if stage == "extract" and model.broker_provider == "provider-a":
            refused.append(payload)
            raise JudgeTransportError(_AUTH_ERROR)

    command, _ = grading_case(respond)
    assert cli.main([*command, *_BROKER, *_POOL, "--auth-failure-threshold", "2"]) == 0
    assert len(refused) == 2 and refused[0] == refused[1]
    (entry,) = _grade_meta(tmp_path)["request_identity_history"]
    assert entry["trigger"] == "auth_failures"


@pytest.mark.parametrize("limit", [0, 2])
def test_pool_switch_cap(tmp_path, grading_case, insight_token_pool, limit, capsys):
    insight_token_pool.providers += ("provider-c",)

    def respond(model, stage, payload):
        if stage == "extract":
            # The first account supplies the earliest reset.
            raise ClaudeUsageLimit(
                _RESET
                if model.broker_provider == "provider-a"
                else "2099-01-02T01:00:00+00:00"
            )

    command, _ = grading_case(respond)
    assert (
        cli.main([*command, *_BROKER, *_POOL, "--max-account-switches", str(limit)])
        == 2
    )
    message = capsys.readouterr().err
    assert _RESET in message
    assert "Account switch limit reached" in message
    assert len(insight_token_pool.requests) == limit + 1
    meta = _grade_meta(tmp_path)
    assert [entry["trigger"] for entry in meta["request_identity_history"]] == [
        *(["usage_limit"] * limit),
        "pool_exhausted",
    ]
    assert meta["request_identity_history"][-1]["replaced_by"] is None
    assert (
        meta["request_identity_history"][-1]["reason"]
        == "pool exhausted: switch limit reached"
    )
    assert (
        meta["requests"]["judge"]["broker_provider"]
        == insight_token_pool.providers[limit]
    )


def test_pool_unavailable_uses_host_reset(tmp_path, grading_case, insight_token_pool):
    insight_token_pool.providers = ("provider-a",)
    insight_token_pool.reset_at = "2099-01-01T02:00:00+00:00"

    def respond(model, stage, payload):
        if stage == "extract":
            raise ClaudeUsageLimit(_RESET)

    _, factory = grading_case(respond, harness_auth="broker")
    with pytest.raises(grade.GradeUsageLimit) as stopped:
        grade.grade_run(
            tmp_path,
            extractor=factory,
            judge=factory,
            claude_token_pool="pool-a",
            progress=None,
        )
    assert stopped.value.reset_at == insight_token_pool.reset_at
    assert "request_identity_history" not in _grade_meta(tmp_path)


def test_pool_exhausted_by_auth_failures_reports_auth(
    grading_case, insight_token_pool, capsys
):
    def respond(model, stage, payload):
        if stage == "extract":
            raise JudgeTransportError(_AUTH_ERROR)

    command, _ = grading_case(respond)
    command += [*_BROKER, *_POOL, "--auth-failure-threshold", "1"]
    assert cli.main(command) == 2
    assert "No eligible account in the Claude token pool after repeated authentication failures" in (
        capsys.readouterr().err
    )
    assert len(insight_token_pool.requests) == 3


def test_fresh_pooled_regrade_can_retry_after_cooldown(
    tmp_path, grading_case, insight_token_pool, capsys
):
    command, _ = grading_case(lambda *_: None)
    command[1] = "regrade"
    command += [*_BROKER, *_POOL, "--extraction", "extract-v2", "--out", "retry"]
    insight_token_pool.providers = ()
    insight_token_pool.reset_at = _RESET

    assert cli.main(command) == 2
    message = capsys.readouterr().err
    assert _RESET in message
    assert "Run the same command after the limit resets." in message
    assert not (tmp_path / "retry").exists()

    insight_token_pool.providers = ("provider-a",)
    assert cli.main(command) == 0
    meta = read_json(tmp_path / "retry" / "grading.json")
    assert meta["requests"]["judge"]["broker_provider"] == "provider-a"
    assert len(insight_token_pool.requests) == 2


def test_pool_omits_unpinned_model_selector(tmp_path, grading_case, insight_token_pool):
    _, factory = grading_case(lambda *_: None, harness_auth="broker", model_id=None)
    grade.grade_run(
        tmp_path,
        extractor=factory,
        judge=factory,
        claude_token_pool="pool-a",
        progress=None,
    )
    [(model, _, _)] = insight_token_pool.requests
    assert model is None
    assert _grade_meta(tmp_path)["requests"]["judge"]["model"] == "harness default"


def test_failed_pool_switch_does_not_reach_final_manifest(
    tmp_path, grading_case, insight_token_pool, monkeypatch
):
    def respond(model, stage, payload):
        if stage == "extract":
            raise ClaudeUsageLimit(_RESET)

    def fail_durable_write(path, data, **kwargs):
        if kwargs.get("durable") and path.name == "grading.json":
            raise OSError("switch write failed")
        write_json(path, data, **kwargs)

    _, factory = grading_case(respond, harness_auth="broker")
    monkeypatch.setattr(grade, "write_json", fail_durable_write)
    with pytest.raises(OSError, match="switch write failed"):
        grade.grade_run(
            tmp_path,
            extractor=factory,
            judge=factory,
            claude_token_pool="pool-a",
            progress=None,
        )
    meta = _grade_meta(tmp_path)
    assert "request_identity_history" not in meta
    assert meta["requests"]["judge"]["broker_provider"] == "provider-a"
    assert len(insight_token_pool.requests) == 2


def test_pool_resume_counts_against_the_cap_and_validates_pins(
    tmp_path,
    grading_case,
    insight_token_pool,
    monkeypatch,
    capsys,
):
    command, _ = grading_case(lambda *_: None)
    monkeypatch.setenv("SEW_CLAUDE_TOKEN_POOL", "pool-a")
    command += _BROKER
    assert cli.main(command) == 0
    insight_token_pool.providers = ("provider-b",)
    before = _grade_meta(tmp_path)
    assert cli.main([*command, "--judge-model", "other"]) == 2
    assert "grading model/auth identity changed" in capsys.readouterr().err
    assert _grade_meta(tmp_path) == before
    assert len(insight_token_pool.requests) == 1
    assert cli.main([*command, "--max-account-switches", "0"]) == 2
    blocked = _grade_meta(tmp_path)
    assert blocked["requests"] == before["requests"]
    assert blocked["request_identity_history"][-1]["trigger"] == "pool_exhausted"
    assert cli.main([*command, "--max-account-switches", "1"]) == 0
    afterward = _grade_meta(tmp_path)
    entry = afterward["request_identity_history"][-1]
    assert entry["trigger"] == "resume"
    assert entry["requests"] == before["requests"]
    assert entry["replaced_by"]["judge"]["broker_provider"] == "provider-b"


def test_resume_switch_consumes_the_only_switch_slot(
    tmp_path,
    grading_case,
    insight_token_pool,
    capsys,
):
    def respond(model, stage, payload):
        if stage == "extract":
            raise ClaudeUsageLimit(_RESET)

    command, _ = grading_case(respond)
    command += [*_BROKER, *_POOL]
    assert cli.main([*command, "--max-account-switches", "0"]) == 2
    insight_token_pool.providers = ("provider-b", "provider-c")
    assert cli.main([*command, "--max-account-switches", "1"]) == 2
    assert _RESET in capsys.readouterr().err
    assert len(insight_token_pool.requests) == 2
    assert [
        entry["trigger"] for entry in _grade_meta(tmp_path)["request_identity_history"]
    ] == [
        "pool_exhausted",
        "resume",
        "pool_exhausted",
    ]


@pytest.mark.parametrize(
    "extra, error",
    [
        (["--harness-auth", "account"], "requires broker auth"),
        (
            ["--extractor-harness", "codex", "--judge-harness", "codex"],
            "requires broker auth",
        ),
        (["--claude-broker-provider", "claude-code"], "mutually exclusive"),
    ],
)
def test_pool_flag_validation(
    grading_case, insight_token_pool, monkeypatch, capsys, extra, error
):
    command, _ = grading_case(lambda *_: None)
    monkeypatch.setenv("SEW_CLAUDE_TOKEN_POOL", "pool-a")
    assert cli.main([*command, *_BROKER, *extra]) == 2
    assert error in capsys.readouterr().err
    assert not insight_token_pool.requests


def test_operator_switch_preserves_legacy_history(
    tmp_path,
    grading_case,
    agent_os_host,
    monkeypatch,
    capsys,
):
    command, _ = grading_case(lambda *_: None)
    command += _BROKER
    monkeypatch.delenv("SEW_CLAUDE_TOKEN_POOL", raising=False)
    monkeypatch.setenv("SEW_CLAUDE_BROKER_PROVIDER", "provider-a")
    assert cli.main(command) == 0
    path = tmp_path / "grading" / "grading.json"
    meta = read_json(path)
    legacy = {
        "requests": meta["requests"],
        "replaced_by": meta["requests"],
        "until": _RESET,
        "recorded_at": _RESET,
        "reason": "Previous operator note.",
        "operator_decision": "Continue the grade.",
    }
    meta["request_identity_history"] = [legacy]
    write_json(path, meta)
    monkeypatch.setenv("SEW_CLAUDE_BROKER_PROVIDER", "provider-b")
    assert cli.main(command) == 2
    assert "grading model/auth identity changed" in capsys.readouterr().err
    assert read_json(path) == meta
    assert (
        cli.main([*command, "--account-switch-reason", "Continue on the replacement."])
        == 0
    )
    old, new = read_json(path)["request_identity_history"]
    assert old == legacy
    assert new["trigger"] == "operator"
    assert new["operator_decision"] == "Continue on the replacement."
    assert new["replaced_by"]["extractor"]["broker_provider"] == "provider-b"


def test_grade_without_a_pool_writes_the_same_bytes(
    tmp_path, grading_case, monkeypatch
):
    from sew.insight import capture

    stamp = "2099-01-01T00:00:00Z"
    monkeypatch.setattr(grade, "now", lambda: stamp)
    monkeypatch.setattr(capture, "now", lambda: stamp, raising=False)
    monkeypatch.setattr(
        grade, "require_pdf_reader", lambda: {"backend": "fixture", "version": "1"}
    )
    _, factory = grading_case(lambda *_: None)
    grade.grade_run(
        tmp_path,
        extractor=factory,
        judge=factory,
        seed=7,
        workers=1,
        progress=None,
    )
    digest = hashlib.sha256()
    for path, data in sorted(_saved_tree(tmp_path / "grading").items()):
        digest.update(path.as_posix().encode() + b"\0" + data + b"\0")
    assert (
        digest.hexdigest()
        == "a5a15cd14c72e43ca452e2463b4adfbb4953b2cd11268719bc509a04d374137d"
    )
