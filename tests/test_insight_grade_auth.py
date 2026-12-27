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
    tree = tmp_path / "grading"
    (tree / "judge" / "Q0.json").unlink()
    calls.clear()
    refused = True
    if refused_model == "extractor":
        assert cli.main(command) == 0
        assert calls == [("judge", "probe"), ("judge", "judge")]
        assert read_json(tree / "grading.json")["skipped_model_roles"][-1]["roles"] == [
            "extractor"
        ]
    else:
        assert cli.main(command) == 2
        assert calls == [("judge", "probe")]
    # A stale extract brings its probe back on the next invocation.
    extract = tree / "extract" / "Q0" / "fixture.json"
    write_json(extract, {**read_json(extract), "cell_sha": "stale"})
    calls.clear()
    assert cli.main(command) == 2
    assert calls == expected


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
    assert (
        "No eligible account in the Claude token pool after repeated authentication failures"
        in (capsys.readouterr().err)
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
    (tmp_path / "grading" / "judge" / "Q0.json").unlink()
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


def test_explicit_claude_selector_wins_over_ambient_alternative(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("SEW_CLAUDE_TOKEN_POOL", "ambient-pool")
    monkeypatch.setenv("SEW_CLAUDE_BROKER_PROVIDER", "claude-code")
    args = SimpleNamespace(
        claude_token_pool="explicit-pool",
        claude_broker_provider=None,
        harness_auth="broker",
    )
    assert cli._insight_pool_role(args) == "explicit-pool"
    args.claude_token_pool, args.claude_broker_provider = None, "claude-code"
    assert cli._insight_pool_role(args) is None
    args.claude_broker_provider = None
    with pytest.raises(cli.SchemaError, match="mutually exclusive"):
        cli._insight_pool_role(args)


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
    for _ in range(2):
        assert (
            cli.main(
                [
                    *command,
                    "--account-switch-reason",
                    "Switch",
                    "--max-account-switches",
                    "0",
                ]
            )
            == 2
        )
        assert "resume with the original provider" in capsys.readouterr().err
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


def test_claude_broker_grade_matches_main(
    tmp_path, broker_regrade, monkeypatch, capsys
):
    stamp = "2099-01-01T00:00:00Z"
    monkeypatch.setattr(grade, "now", lambda: stamp)
    monkeypatch.setattr(
        grade, "require_pdf_reader", lambda: {"backend": "fixture", "version": "1"}
    )
    monkeypatch.setattr(
        broker_auth,
        "claude_code_env",
        lambda *args, provider, **kwargs: broker_auth.BrokerClaudeEnv(
            "fixture-token", "fixture-fingerprint", "fixture-expiry", provider
        ),
    )
    prompts = []
    reply = FakeTransport(lambda *_: None)

    def spawn(*args, prompt, **kwargs):
        prompts.append(prompt)
        response = reply(json.loads(prompt.split("\n", 1)[1]))
        return ProcessOutcome(
            exit_code=0,
            events=[
                {
                    "event": {
                        "type": "result",
                        "subtype": "success",
                        "result": json.dumps(response),
                    }
                }
            ],
        )

    monkeypatch.setattr(judge_transport, "spawn_and_capture", spawn)
    command = [*broker_regrade, "--seed", "7"]
    command[1] = "grade"
    assert cli.main(command) == 0
    output = capsys.readouterr()
    assert not output.err
    files = _saved_tree(tmp_path / "grading")
    transcript = [
        *(prompt.encode() for prompt in prompts),
        *(
            path.as_posix().encode() + b"\0" + data
            for path, data in sorted(files.items())
        ),
        output.out.replace(str(tmp_path), "FIXTURE").encode(),
    ]
    assert (
        hashlib.sha256(b"\0".join(transcript)).hexdigest()
        == "6377377a10d0248f9c9793a3ec2974eef2f6a4cc283b0af85cd0f480706bc913"
    )


@pytest.fixture
def codex_grade(broker_regrade, monkeypatch, agent_os_host):
    class Broker:
        requests = []
        launches = []
        provider = "codex"
        report_provider = True
        ignore_pin = False
        outcome = None

        def auth(self, harness, *, model=None, provider=None):
            self.requests.append((harness, model, provider))
            if harness == "claude-code":
                return {
                    "env": {"ANTHROPIC_AUTH_TOKEN": "fixture-token"},
                    "fingerprint": "fixture-fingerprint",
                    "expires_at": "fixture-expiry",
                    "provider": provider,
                }
            return {
                "auth": {
                    "last_refresh": "2020-01-01T00:00:00Z",
                    "tokens": {
                        "access_token": "fixture-token",
                        "refresh_token": "agent-os-per-worker-placeholder-no-rotate",
                        "expires_at": 4102444800,
                    },
                },
                **(
                    {
                        "provider": (None if self.ignore_pin else provider)
                        or self.provider
                    }
                    if self.report_provider
                    else {}
                ),
            }

        def spawn(self, *args, prompt, protocol, **kwargs):
            payload = json.loads(prompt.split("\n", 1)[1])
            harness = protocol.harness_id
            stage = _stage(payload)
            self.launches.append((harness, stage, prompt))
            if self.outcome and (failure := self.outcome(harness, stage)):
                return failure
            response = json.dumps(FakeTransport(lambda *_: None)(payload))
            event = (
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": response},
                }
                if harness == "codex"
                else {"type": "result", "subtype": "success", "result": response}
            )
            return ProcessOutcome(exit_code=0, events=[{"event": event}])

    broker = Broker()
    monkeypatch.setattr(agent_os_host, "harness_auth", broker.auth)
    monkeypatch.setattr(
        broker_auth,
        "_bounded_broker_credentials",
        lambda harness, log, env, model, provider, timeout: (
            broker_auth._broker_credentials(
                harness, log, env, model_id=model, provider=provider
            )
        ),
    )
    monkeypatch.setattr(judge_transport, "spawn_and_capture", broker.spawn)
    monkeypatch.setattr(
        grade,
        "_default_capture",
        lambda url: " ".join(_CLAIMS) * 10 + f" Section {url.rsplit('/', 1)[-1]}.",
    )
    monkeypatch.delenv("SEW_CODEX_BROKER_PROVIDER", raising=False)
    monkeypatch.setenv("SEW_CLAUDE_BROKER_PROVIDER", "claude-code")
    command = broker_regrade[:]
    selection = command.index("--claude-broker-provider")
    del command[selection : selection + 2]
    return broker, command


@pytest.mark.parametrize(
    ("extractor", "judge", "pin_source"),
    [
        ("claude-code", "codex", "flag"),
        ("codex", "claude-code", "env"),
        ("codex", "codex", "flag"),
        ("claude-code", "codex", "broker"),
        ("claude-code", "codex", "legacy"),
    ],
)
def test_codex_grade_records_role_identity(
    tmp_path, codex_grade, monkeypatch, capsys, extractor, judge, pin_source
):
    broker, command = codex_grade
    command[1] = "grade"
    command += ["--extractor-harness", extractor, "--judge-harness", judge]
    pin = None
    if pin_source == "flag":
        monkeypatch.setenv("SEW_CODEX_BROKER_PROVIDER", "codex")
        pin = "codex-corp"
        command += ["--codex-broker-provider", pin]
    elif pin_source == "env":
        pin = "codex-corp"
        monkeypatch.setenv("SEW_CODEX_BROKER_PROVIDER", pin)
    elif pin_source == "legacy":
        broker.report_provider = False
    manifest = read_json(tmp_path / "manifest.json")
    manifest["extractor_model"] = "shared"
    write_json(tmp_path / "manifest.json", manifest)
    selection = command.index("--extractor-model")
    del command[selection : selection + 2]
    assert cli.main(command) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["claims"] > 0
    assert result["errors"] == []
    requests = read_json(tmp_path / "grading" / "grading.json")["requests"]
    served = (pin or broker.provider) if broker.report_provider else None
    for role, harness in [("extractor", extractor), ("judge", judge)]:
        assert requests[role]["harness"] == harness
        assert requests[role]["model"] == "shared"
        assert requests[role]["broker_provider"] == (
            served if harness == "codex" else "claude-code"
        )
    assert {(harness, provider) for harness, _, provider in broker.requests} == {
        (harness, pin if harness == "codex" else "claude-code")
        for harness in {extractor, judge}
    }


@pytest.mark.parametrize("command_name", ["grade", "regrade", "rubric"])
def test_codex_pin_requires_broker_auth(codex_grade, capsys, command_name):
    broker, command = codex_grade
    if command_name == "rubric":
        command = ["insight", "rubric", "--run", command[3]]
    command[1] = command_name
    assert (
        cli.main(
            [
                *command,
                "--judge-harness",
                "codex",
                "--harness-auth",
                "account",
                "--codex-broker-provider",
                "codex",
            ]
        )
        == 2
    )
    assert "--codex-broker-provider requires broker auth" in capsys.readouterr().err
    assert not broker.requests


def test_codex_pin_requires_codex_role(codex_grade, capsys):
    broker, command = codex_grade
    assert cli.main([*command, "--codex-broker-provider", "codex"]) == 2
    assert "at least one codex harness" in capsys.readouterr().err
    assert not broker.requests


@pytest.mark.parametrize("auth", ["broker", "account"])
def test_codex_env_default_requires_broker_codex_role(codex_grade, monkeypatch, auth):
    broker, command = codex_grade
    monkeypatch.setenv("SEW_CODEX_BROKER_PROVIDER", "codex-corp")
    if auth == "account":
        command[command.index("--harness-auth") + 1] = auth
        command += ["--judge-harness", "codex"]
    assert cli.main(command) == 0
    assert all(harness == "claude-code" for harness, _, _ in broker.requests)


@pytest.mark.parametrize("legacy", [True, False])
def test_codex_pin_requires_host_confirmation(tmp_path, codex_grade, capsys, legacy):
    broker, command = codex_grade
    broker.report_provider = not legacy
    broker.ignore_pin = True
    assert (
        cli.main(
            [
                *command,
                "--judge-harness",
                "codex",
                "--codex-broker-provider",
                "codex-corp",
            ]
        )
        == 2
    )
    expected = (
        "host too old"
        if legacy
        else "broker did not confirm the requested Codex provider"
    )
    assert expected in capsys.readouterr().err
    assert not broker.launches
    assert not (tmp_path / "grading-extract-v2").exists()


@pytest.mark.parametrize("pinned", [True, False])
def test_codex_provider_change_requires_operator_reason(
    tmp_path, codex_grade, capsys, pinned
):
    broker, command = codex_grade
    command += ["--judge-harness", "codex"]
    initial_pin = ["--codex-broker-provider", "codex"] if pinned else []
    assert cli.main([*command, *initial_pin]) == 0
    path = tmp_path / "grading-extract-v2" / "grading.json"
    (path.parent / "judge" / "Q0.json").unlink()
    saved = path.read_bytes()
    broker.launches.clear()
    broker.provider = "codex-corp"
    replacement_pin = ["--codex-broker-provider", "codex-corp"] if pinned else []
    resume = [*command, "--resume", *replacement_pin]
    assert cli.main(resume) == 2
    assert "grading model/auth identity changed" in capsys.readouterr().err
    assert path.read_bytes() == saved
    assert not broker.launches
    assert (
        cli.main([*resume, "--account-switch-reason", "Continue on the replacement."])
        == 0
    )
    meta = read_json(path)
    assert meta["requests"]["judge"]["broker_provider"] == "codex-corp"
    (change,) = meta["request_identity_history"]
    assert change["trigger"] == "operator"
    assert change["requests"]["judge"]["broker_provider"] == "codex"
    assert {stage for _, stage, _ in broker.launches} == {"probe", "judge"}


def test_lazy_codex_provider_change_records_operator_reason(
    tmp_path, codex_grade, monkeypatch
):
    broker, command = codex_grade
    command += ["--judge-harness", "codex"]
    assert cli.main(command) == 0
    path = tmp_path / "grading-extract-v2" / "grading.json"
    (path.parent / "judge" / "Q0.json").unlink()
    broker.provider = "codex-corp"
    monkeypatch.setattr(grade, "_remaining_roles", lambda *args: set())

    assert cli.main([*command, "--resume", "--account-switch-reason", "Approved rotation"]) == 0
    meta = read_json(path)
    assert meta["requests"]["judge"]["broker_provider"] == "codex-corp"
    (change,) = meta["request_identity_history"]
    assert change["operator_decision"] == "Approved rotation"
    assert change["requests"]["judge"]["broker_provider"] == "codex"


@pytest.mark.parametrize("missing", [False, True])
def test_codex_grade_resumes_with_unknown_provider(tmp_path, codex_grade, missing):
    broker, command = codex_grade
    broker.report_provider = False
    command += ["--judge-harness", "codex", "--max-account-switches", "0"]
    assert cli.main(command) == 0
    path = tmp_path / "grading-extract-v2" / "grading.json"
    if missing:
        meta = read_json(path)
        del meta["requests"]["judge"]["broker_provider"]
        write_json(path, meta)
    (path.parent / "judge" / "Q0.json").unlink()
    broker.report_provider = True
    broker.launches.clear()
    assert cli.main([*command, "--resume"]) == 0
    meta = read_json(path)
    assert meta["requests"]["judge"]["broker_provider"] == "codex"
    assert "request_identity_history" not in meta
    assert {stage for _, stage, _ in broker.launches} == {"probe", "judge"}


def test_codex_usage_limit_before_grading_tree(tmp_path, codex_grade, capsys):
    broker, command = codex_grade
    broker.outcome = lambda harness, stage: (
        ProcessOutcome(exit_code=1, stderr_tail="HTTP 429 Too Many Requests")
        if harness == "codex"
        else None
    )
    assert cli.main([*command, "--extractor-harness", "codex"]) == 2
    message = capsys.readouterr().err
    assert "Codex usage limit reached for the extractor role" in message
    assert "--resume" not in message
    assert not (tmp_path / "grading-extract-v2").exists()


@pytest.mark.parametrize("regrade", [False, True])
def test_codex_usage_limit_checkpoints_and_resumes(
    tmp_path, codex_grade, capsys, regrade
):
    broker, command = codex_grade
    command += ["--judge-harness", "codex"]
    if not regrade:
        command[1] = "grade"
    verification = 0

    def refuse(harness, stage):
        nonlocal verification
        if stage == "verify":
            verification += 1
            if verification == 2:
                return ProcessOutcome(
                    exit_code=1,
                    events=[
                        {
                            "event": {
                                "type": "turn.failed",
                                "error": {
                                    "code": "usage_limit_reached",
                                    "resets_at": "2099-01-01T00:00:00Z",
                                },
                            }
                        }
                    ],
                )
        return None

    broker.outcome = refuse
    assert cli.main(command) == 2
    message = capsys.readouterr().err
    assert (
        "Codex usage limit reached for the judge role (resets 2099-01-01T00:00:00Z)"
        in message
    )
    assert ("--resume" in message) == regrade
    tree = tmp_path / ("grading-extract-v2" if regrade else "grading")
    assert len(list((tree / "verify").glob("*.json"))) == 1
    assert read_json(tree / "grading.json")["incomplete_questions"] == []
    refused = broker.launches[-1]
    completed = [call for call in broker.launches[:-1] if call[1] != "probe"]

    broker.outcome = None
    broker.launches.clear()
    assert cli.main([*command, *(["--resume"] if regrade else [])]) == 0
    resumed = [call for call in broker.launches if call[1] != "probe"]
    assert not set(resumed).intersection(completed)
    assert resumed.count(refused) == 1
    assert len(list((tree / "verify").glob("*.json"))) == 3


def test_codex_sign_in_failures_reach_grade_auth_threshold(
    tmp_path, codex_grade, capsys
):
    broker, command = codex_grade
    broker.outcome = lambda harness, stage: (
        ProcessOutcome(exit_code=1, stderr_tail="Not logged in. Run codex login.")
        if harness == "codex" and stage == "extract"
        else None
    )
    assert cli.main([*command, "--extractor-harness", "codex"]) == 3
    message = capsys.readouterr().err
    assert "2 consecutive harness_auth_failed" in message
    assert "--resume" in message
    assert [stage for _, stage, _ in broker.launches].count("extract") == 2
    assert not (tmp_path / "grading-extract-v2" / "extract").exists()


@pytest.mark.parametrize(
    "stop", ["usage", "drift", "pin_missing", "pin_mismatch", "auth"]
)
def test_codex_resumes_partial_per_result_extraction(
    tmp_path, codex_grade, capsys, stop
):
    broker, command = codex_grade
    command += ["--extractor-harness", "codex"]
    if stop.startswith("pin_"):
        command += ["--codex-broker-provider", "codex"]
    if stop == "auth":
        command[command.index("--auth-failure-threshold") + 1] = "1"
    cell_path = min((tmp_path / "cells").glob("*/*.json"))
    cell = read_json(cell_path)
    first = cell["items"][0]
    cell["items"].append({**first, "url": first["url"] + "?part=2"})
    write_json(cell_path, cell)
    extraction_calls = 0

    def refuse_second_result(harness, stage):
        nonlocal extraction_calls
        if stage == "extract":
            extraction_calls += 1
            if extraction_calls == 1 and stop == "drift":
                broker.provider = "codex-corp"
            if extraction_calls == 1 and stop == "pin_missing":
                broker.report_provider = False
            if extraction_calls == 1 and stop == "pin_mismatch":
                broker.provider = "codex-corp"
                broker.ignore_pin = True
            if extraction_calls == 2:
                return ProcessOutcome(
                    exit_code=1,
                    stderr_tail=(
                        "HTTP 429 Too Many Requests"
                        if stop == "usage"
                        else "not logged in"
                    ),
                )
        return None

    broker.outcome = refuse_second_result
    assert cli.main(command) == (3 if stop == "auth" else 2)
    provider_stop = stop in {"drift", "pin_missing", "pin_mismatch"}
    if provider_stop:
        assert "Codex broker provider changed" in capsys.readouterr().err
    tree = tmp_path / "grading-extract-v2"
    assert not (tree / "extract" / cell_path.parent.name / cell_path.name).exists()
    assert "in_progress" not in read_json(tree / "grading.json")["grading_cost"]
    completed, *refused = [
        prompt for _, stage, prompt in broker.launches if stage == "extract"
    ]
    assert len(refused) == (0 if provider_stop else 1)
    broker.launches.clear()
    broker.outcome = None
    broker.provider = "codex"
    broker.report_provider = True
    broker.ignore_pin = False
    assert cli.main([*command, "--resume"]) == 0
    resumed = [prompt for _, stage, prompt in broker.launches if stage == "extract"]
    assert completed not in resumed
    assert all(resumed.count(prompt) == 1 for prompt in refused)


def test_worker_class_host_pause_resumes_partial_extraction(
    tmp_path, codex_grade, class_host, monkeypatch, capsys
):
    from sew.worker_classes import WorkerClassHostFailure

    broker, command = codex_grade
    command = command[:6] + [
        "--extraction",
        "extract-v2",
        "--extractor-worker-class",
        "class-b",
        "--judge-worker-class",
        "class-a",
    ]
    cell_path = min((tmp_path / "cells").glob("*/*.json"))
    cell = read_json(cell_path)
    first = cell["items"][0]
    cell["items"].append({**first, "url": first["url"] + "?part=2"})
    write_json(cell_path, cell)
    select = class_host.worker_class_auth
    pause = True

    def auth(candidates, **options):
        if pause and candidates == ["class-b"] and broker.launches:
            raise WorkerClassHostFailure("Fixture worker class host outage.")
        binding = select(candidates, **options)
        return {
            **broker.auth(
                binding["harness"], model=binding["model"], provider=binding["provider"]
            ),
            **binding,
        }

    monkeypatch.setattr(class_host, "worker_class_auth", auth)
    assert cli.main(command) == 2
    assert "Fixture worker class host outage." in capsys.readouterr().err
    [(_, stage, completed)] = broker.launches
    assert stage == "extract"
    tree = tmp_path / "grading-extract-v2"
    assert len(list(tree.glob("**/pending/*.json"))) == 1
    assert (
        read_json(tree / "grading.json")["grading_cost"]["by_role"]["extractor"][
            "calls"
        ]
        == 1
    )
    pause = False
    broker.launches.clear()
    assert cli.main([*command, "--resume"]) == 0
    resumed = [prompt for _, stage, prompt in broker.launches if stage == "extract"]
    assert len(resumed) == 3
    assert completed not in resumed
    assert not list(tree.glob("**/pending/*.json"))


@pytest.mark.parametrize("interruption", [None, "timed_out", "budget_killed"])
def test_codex_refusal_ignores_transient_stderr_429(interruption):
    reconnect = {"event": {"type": "error", "message": "Reconnecting..."}}
    message = "HTTP 429 Too Many Requests" if interruption else "unavailable"
    failure = {
        "event": {
            "type": "turn.failed",
            "error": {"message": message},
        }
    }
    outcome = ProcessOutcome(
        exit_code=1,
        events=[reconnect, failure],
        stderr_tail="HTTP 429 Too Many Requests",
        **({interruption: True} if interruption else {}),
    )
    assert judge_transport._codex_refusal(outcome, ()) is None


@pytest.mark.parametrize("message", ["HTTP 401 Unauthorized", "service unavailable"])
def test_codex_refusal_prefers_structured_auth_errors(message):
    outcome = ProcessOutcome(
        exit_code=1,
        events=[{"event": {"type": "turn.failed", "error": {"message": message}}}],
        stderr_tail="token refresh: HTTP 401 Unauthorized",
    )
    refusal = judge_transport._codex_refusal(outcome, ())
    if message.startswith("HTTP 401"):
        assert "harness_auth_failed" in str(refusal)
    else:
        assert refusal is None


@pytest.mark.parametrize(
    "stderr",
    [
        "read 401 bytes",
        "tool: HTTP 401 Unauthorized",
        "token refresh failed: connection reset",
    ],
)
def test_codex_refusal_ignores_unrelated_stderr_auth(stderr):
    outcome = ProcessOutcome(
        exit_code=1,
        events=[{"event": {"type": "thread.started"}}],
        stderr_tail=stderr,
    )
    assert judge_transport._codex_refusal(outcome, ()) is None


def test_codex_refusal_uses_stderr_auth_after_nonterminal_event():
    outcome = ProcessOutcome(
        exit_code=1,
        events=[{"event": {"type": "thread.started"}}],
        stderr_tail="token refresh: HTTP 401 Unauthorized",
    )
    assert "harness_auth_failed" in str(judge_transport._codex_refusal(outcome, ()))


@pytest.mark.parametrize(
    ("text", "reset"),
    [
        (
            "You've hit your usage limit. Try again at Dec 21, 10:00 AM.",
            "Dec 21, 10:00 AM",
        ),
        (
            'unexpected status 429: {"error":{"resets_at":4070908800}}',
            "2099-01-01T00:00:00+00:00",
        ),
    ],
)
def test_codex_limit_retains_cli_reset(codex_grade, capsys, text, reset):
    broker, command = codex_grade
    broker.outcome = lambda harness, stage: (
        ProcessOutcome(exit_code=1, stderr_tail=text) if harness == "codex" else None
    )
    assert cli.main([*command, "--judge-harness", "codex"]) == 2
    assert f"resets {reset}" in capsys.readouterr().err


def test_codex_transient_process_failure_retries(codex_grade):
    broker, command = codex_grade

    def fail_once(harness, stage):
        if stage == "verify":
            broker.outcome = None
            return ProcessOutcome(
                exit_code=1, stderr_tail="HTTP 503 Service Unavailable"
            )
        return None

    broker.outcome = fail_once
    assert cli.main([*command, "--judge-harness", "codex"]) == 0
    attempts = Counter(
        prompt for _, stage, prompt in broker.launches if stage == "verify"
    )
    assert sorted(attempts.values()) == [1, 1, 2]


def test_rubric_routes_codex_pin_to_codex_roles(codex_grade, monkeypatch):
    from sew.insight import rubric

    _, grade_command = codex_grade
    seen = {}

    def grade_reports(run_dir, *, writer, primary, agreement, **options):
        seen.update(writer=writer, primary=primary, agreement=agreement)
        return {}

    monkeypatch.setattr(rubric, "grade_reports", grade_reports)
    command = [
        "insight",
        "rubric",
        "--run",
        grade_command[3],
        "--writer-harness",
        "codex",
        "--harness-auth",
        "broker",
        "--codex-broker-provider",
        "codex-corp",
    ]
    assert cli.main(command) == 0
    assert [
        seen[role].codex_broker_provider for role in ("writer", "primary", "agreement")
    ] == [
        "codex-corp",
        None,
        "codex-corp",
    ]
    assert [
        seen[role].claude_broker_provider for role in ("writer", "primary", "agreement")
    ] == [
        None,
        "claude-code",
        None,
    ]


def test_reproduction_routes_redacted_pins_by_harness():
    from sew.insight.publish import _PublicAccounts, _reproduce

    requests = {
        "extractor": {
            "harness": "claude-code",
            "model": "fixture-extractor",
            "auth_source": "broker",
            "broker_provider": "claude-code",
        },
        "judge": {
            "harness": "codex",
            "model": "fixture-judge",
            "auth_source": "broker",
            "broker_provider": "codex-corp",
        },
    }
    method = {"requests": requests}
    public_method = _PublicAccounts(method).redact(method)
    summary = {
        "run": {"judge": public_method["requests"]["judge"], "set_sha256": "fixture"},
        "set": {"title": "Synthetic grading", "set_id": "fixture"},
        "arms": [],
        "imported": [],
        "spend": {},
    }
    text = _reproduce(summary, {"profiles": {}}, method=public_method)
    assert "--extractor-model fixture-extractor --judge-model fixture-judge" in text
    assert (
        "--claude-broker-provider BROKER_PROVIDER --codex-broker-provider CODEX_PROVIDER"
        in text
    )
    assert "codex-corp" not in text


@pytest.mark.parametrize("trigger", ["usage_limit", "auth_failures", "at_floor"])
def test_worker_class_grade_switches_one_role(
    tmp_path, grading_case, class_host, trigger
):
    calls = []

    def respond(model, stage, payload):
        calls.append((stage, model.worker_class, model.model_id))
        if model.worker_class == "class-a":
            if trigger == "usage_limit":
                raise ClaudeUsageLimit(_RESET)
            if trigger == "auth_failures":
                raise JudgeTransportError(_AUTH_ERROR)
            class_host.states["class-a"] = "at_floor"

    command, _ = grading_case(respond, questions=2)
    assert (
        cli.main(
            [
                *command,
                "--extractor-worker-class",
                "class-a,class-b",
                "--judge-worker-class",
                "class-c",
                "--auth-failure-threshold",
                "2",
            ]
        )
        == 0
    )
    assert sum(name == "class-a" for _, name, _ in calls) == (
        2 if trigger == "auth_failures" else 1
    )
    assert any(stage == "extract" and name == "class-b" for stage, name, _ in calls)
    assert {name for stage, name, _ in calls if stage != "extract"} == {"class-c"}
    method = _grade_meta(tmp_path)
    (switch,) = method["worker_class_switches"]
    assert switch.pop("time")
    assert switch == {
        "role": "extractor",
        "from": "class-a",
        "to": "class-b",
        "trigger": trigger,
        "model_before": "shared",
        "model_after": "shared",
    }
    assert method["worker_class_roles"]["judge"]["worker_class"] == "class-c"


@pytest.mark.parametrize("allow_change", [False, True])
def test_worker_class_method_guard(
    tmp_path, grading_case, class_host, capsys, allow_change
):
    class_host.models["class-b"] = "alternate"

    def respond(model, *_):
        if model.worker_class == "class-a":
            raise ClaudeUsageLimit(_RESET)

    command, _ = grading_case(respond)
    options = [
        "--extractor-worker-class",
        "class-a,class-b",
        "--judge-worker-class",
        "class-c",
    ]
    if allow_change:
        assert (
            cli.main(
                [
                    *command,
                    *options,
                    "--allow-model-change",
                    "extractor",
                    "--model-change-reason",
                    "Continue with the alternate model.",
                ]
            )
            == 0
        )
        method = _grade_meta(tmp_path)
        (switch,) = method["worker_class_switches"]
        assert switch["model_before"] == "shared"
        assert switch["model_after"] == "alternate"
        assert "Continue with the alternate model." in grade_report_caveats(method)[0]
    else:
        assert cli.main([*command, *options]) == 2
        message = capsys.readouterr().err
        assert "extractor role" in message and "class-a: usage_limit" in message
        assert (
            "class-b: does not allow pinned model shared" in message
            and _RESET in message
        )
        assert not list((tmp_path / "grading" / "extract").glob("*/*.json"))
        assert not list((tmp_path / "grading" / "judge").glob("*.json"))


def grade_report_caveats(method):
    from sew.worker_classes import model_change_caveats

    return model_change_caveats(method)


def test_worker_classes_select_ready_candidate_and_skip_idle_extractor(
    tmp_path, grading_case, class_host, capsys, monkeypatch
):
    command, _ = grading_case(lambda *_: None)
    class_host.states["class-a"] = "exhausted"
    class_host.chains["class-a"] = ["class-b"]
    monkeypatch.setenv("SEW_EXTRACTOR_WORKER_CLASS", "class-a")
    command += ["--judge-worker-class", "class-c"]
    assert cli.main(command) == 0
    method = _grade_meta(tmp_path)
    assert method["worker_class_roles"]["extractor"]["worker_class"] == "class-b"
    assert method["worker_class_refusals"]["extractor"] == {"class-a": "exhausted"}
    tree = tmp_path / "grading"
    (tree / "judge" / "Q0.json").unlink()
    class_host.states["class-b"] = "at_floor"
    class_host.capacity.clear()
    assert cli.main(command) == 0
    assert set(class_host.capacity) == {"class-c"}
    assert _grade_meta(tmp_path)["skipped_model_roles"][-1]["roles"] == ["extractor"]
    extract = tree / "extract" / "Q0" / "fixture.json"
    write_json(extract, {**read_json(extract), "cell_sha": "stale"})
    assert cli.main(command) == 2
    assert "class-b: at_floor" in capsys.readouterr().err


def test_worker_class_old_host_and_legacy_selectors(
    grading_case, monkeypatch, capsys, class_host
):
    command, _ = grading_case(lambda *_: None)
    options = ["--extractor-worker-class", "class-a", "--judge-worker-class", "class-c"]
    with monkeypatch.context() as old_host:
        old_host.setattr("sew.worker_classes.get_host", host.StandaloneHost)
        assert cli.main([*command, *options]) == 2
        assert "host too old for worker classes" in capsys.readouterr().err
    assert cli.main([*command, *options, "--claude-token-pool", "pool-a"]) == 2
    assert "for the same role" in capsys.readouterr().err
    assert not class_host.auth


def test_worker_class_switch_cap_is_shared(tmp_path, grading_case, class_host, capsys):
    class_host.models["class-c"] = "shared"

    def respond(model, *_):
        if model.worker_class in {"class-a", "class-c"}:
            raise ClaudeUsageLimit(_RESET)

    command, _ = grading_case(respond)
    assert (
        cli.main(
            [
                *command,
                "--extractor-worker-class",
                "class-a,class-b",
                "--judge-worker-class",
                "class-c,class-b",
                "--max-account-switches",
                "1",
            ]
        )
        == 2
    )
    assert "class-b: account switch limit reached" in capsys.readouterr().err
    assert len(_grade_meta(tmp_path)["worker_class_switches"]) == 1


def test_worker_class_transports_use_only_sdk_receipts(
    tmp_path, codex_grade, class_host, monkeypatch
):
    broker, command = codex_grade
    command = command[:6] + [
        "--extraction",
        "extract-v2",
        "--extractor-worker-class",
        "class-a",
        "--judge-worker-class",
        "class-b",
    ]
    monkeypatch.setenv("SEW_CLAUDE_BROKER_PROVIDER", "claude-code")
    monkeypatch.setenv("SEW_CODEX_BROKER_PROVIDER", "codex")
    select = class_host.worker_class_auth
    issued = []

    def worker_auth(*args, **kwargs):
        binding = select(*args, **kwargs)
        receipt = broker.auth(
            binding["harness"], model=binding["model"], provider=binding["provider"]
        )
        issued.append(binding["harness"])
        return {**receipt, **binding}

    monkeypatch.setattr(class_host, "worker_class_auth", worker_auth)

    def legacy_credentials(*args, **kwargs):
        pytest.fail(
            "worker class transport requested credentials from legacy broker auth"
        )

    monkeypatch.setattr(broker_auth, "_bounded_broker_credentials", legacy_credentials)
    assert cli.main(command) == 0
    assert set(issued) == {"claude-code", "codex"}
    assert {harness for harness, _, _ in broker.launches} == set(issued)
    assert all(stage != "probe" for _, stage, _ in broker.launches)
    assert b"fixture-token" not in b"".join(
        _saved_tree(tmp_path / "grading-extract-v2").values()
    )


@pytest.mark.parametrize(
    "command, required, roles",
    [
        (["bakeoff", "grade"], ["fixture"], ("judge", "second-judge")),
        (["gap", "agree"], ["fixture", "--catalog-root", "fixture"], ("agreement",)),
        (
            ["gap", "run"],
            ["--harness", "codex", "--model", "fixture", "--arm", "native"],
            ("judge", "second-judge"),
        ),
        (
            ["gap", "calibrate"],
            ["--harness", "codex", "--model", "fixture"],
            ("judge", "second-judge"),
        ),
        (["topic", "expand"], ["--topic", "fixture"], ("extractor",)),
        (["topic", "run"], ["--topic", "fixture"], ("extractor",)),
        (["topic", "grade"], ["--run", "fixture"], ("extractor", "judge")),
        (["topic", "brief"], ["--run", "fixture"], ("extractor", "judge")),
        (["persona", "run"], ["--set", "fixture", "--max-usd", "1"], ("extractor",)),
        (
            ["persona", "grade"],
            ["--set", "fixture", "--max-usd", "1"],
            ("extractor", "judge"),
        ),
    ],
)
def test_short_commands_parse_worker_class_roles(command, required, roles, class_host):
    flags = [
        part for role in roles for part in (f"--{role}-worker-class", "class-a,class-b")
    ]
    args = cli.build_parser().parse_args([*command, *required, *flags])
    assert cli._worker_class_options(args) == dict.fromkeys(
        roles, ("class-a", "class-b")
    )
    assert not class_host.auth


@pytest.mark.parametrize(
    "command",
    [
        ["persona", "run", "--set", "fixture", "--max-usd", "1"],
        ["topic", "run", "--topic", "fixture"],
    ],
)
def test_live_gate_precedes_worker_class_auth(command, class_host, monkeypatch):
    monkeypatch.delenv(cli.LIVE_ENV, raising=False)
    assert cli.main([*command, "--extractor-worker-class", "class-a"]) == 2
    assert not class_host.auth
    assert not class_host.capacity


def test_worker_class_preview_uses_registry_without_capacity_or_auth(class_host):
    class_host.states["class-a"] = "exhausted"
    args = cli.build_parser().parse_args(
        ["topic", "run", "--topic", "fixture", "--extractor-worker-class", "class-a"]
    )
    args.worker_classes = cli._worker_class_options(args)
    assert cli._single_worker_transport(args, "extractor", None, preview=True) == {
        "worker_class": "class-a",
        "harness": "claude-code",
        "model": "shared",
    }
    assert not class_host.auth
    assert not class_host.capacity


def test_gap_worker_class_refuses_wrong_harness_before_auth(class_host):
    args = cli.build_parser().parse_args(
        ["gap", "agree", "fixture", "--catalog-root", "fixture", "--agreement-worker-class", "class-a"]
    )
    args.worker_classes = cli._worker_class_options(args)
    from sew.worker_classes import WorkerClassStop

    with pytest.raises(WorkerClassStop, match="requires the codex harness"):
        cli._gap_agree(args)
    assert not class_host.auth


def test_worker_class_provider_rotation_is_recorded(class_host, monkeypatch):
    from threading import RLock

    from sew.worker_classes import WorkerClassRole, WorkerClassRouter

    metadata = {}
    router = WorkerClassRouter(
        {"judge": WorkerClassRole(("class-a",), None)}, "fixture", RLock(),
        metadata, lambda: None,
    )
    binding = router.bind("judge")
    issue = class_host.worker_class_auth
    monkeypatch.setattr(
        class_host, "worker_class_auth",
        lambda *args, **kwargs: {**issue(*args, **kwargs), "provider": "rotated"},
    )
    transport = router.transport("judge", binding, judge_transport.HarnessJudgeTransport)
    assert transport.worker_class_auth()["provider"] == "rotated"
    assert transport.worker_class_auth()["provider"] == "rotated"
    assert metadata["worker_class_roles"]["judge"]["provider"] == "rotated"
    (change,) = metadata["worker_class_provider_history"]
    assert (change["from"], change["to"]) == ("fixture-provider", "rotated")


def test_worker_class_auth_retries_transient_sdk_errors(class_host, monkeypatch):
    issue = class_host.worker_class_auth
    delays = []
    monkeypatch.setattr("sew.worker_classes.sleep", delays.append)

    def auth(*args, **kwargs):
        if not delays:
            raise TimeoutError("fixture timeout")
        return issue(*args, **kwargs)

    monkeypatch.setattr(class_host, "worker_class_auth", auth)
    args = cli.build_parser().parse_args(
        ["topic", "run", "--topic", "fixture", "--extractor-worker-class", "class-a"]
    )
    args.worker_classes = cli._worker_class_options(args)
    assert cli._single_worker_transport(args, "extractor", None).worker_class == "class-a"
    assert delays == [0.1]


def test_worker_class_call_retries_transient_capacity_errors(class_host, monkeypatch):
    from threading import RLock

    from sew.worker_classes import WorkerClassRole, WorkerClassRouter

    router = WorkerClassRouter(
        {"judge": WorkerClassRole(("class-a",), None)},
        "fixture", RLock(), {}, lambda: None,
    )
    binding = router.bind("judge")
    original = class_host.worker_class_capacity
    attempts = iter([TimeoutError(), ConnectionError(), None])
    delays = []
    monkeypatch.setattr("sew.worker_classes.sleep", delays.append)

    def capacity(*args, **kwargs):
        if failure := next(attempts):
            raise failure
        return original(*args, **kwargs)

    monkeypatch.setattr(class_host, "worker_class_capacity", capacity)
    assert router.call("judge", lambda current: current) is binding
    assert delays == [0.1, 0.2]


def test_worker_class_sdk_classifies_keyword_only_host_errors(class_host):
    from threading import RLock

    from sew.worker_classes import WorkerClassHostFailure, WorkerClassRouter

    router = WorkerClassRouter({}, "fixture", RLock(), {}, lambda: None)

    def operation(*, worker_class):
        raise router._sdk_host_unavailable("Invalid worker class route response")

    with pytest.raises(WorkerClassHostFailure, match="returned an invalid route"):
        router._sdk_call(operation, worker_class="class-a")


def test_worker_class_auth_resolution_refusal_is_a_credential_failure(class_host, monkeypatch):
    from threading import RLock
    from types import SimpleNamespace

    from sew.judge_transport import JudgeTransportError
    from sew.worker_classes import WorkerClassRole, WorkerClassRouter

    router = WorkerClassRouter(
        {"judge": WorkerClassRole(("class-a",), None)},
        "fixture", RLock(), {}, lambda: None,
    )
    binding = router.bind("judge")

    def auth(names, **kwargs):
        assert names == ["class-a"]
        raise router._sdk_host_unavailable(
            "Worker class 'class-a' is unknown, disabled, or unavailable in the live registry"
        )

    monkeypatch.setattr(class_host, "worker_class_auth", auth)
    transport = router.transport("judge", binding, SimpleNamespace)
    with pytest.raises(JudgeTransportError, match="harness_auth_failed"):
        transport.worker_class_auth()


@pytest.mark.parametrize("live", [False, True])
def test_persona_run_refuses_codex_worker_before_auth(class_host, monkeypatch, capsys, live):
    from sew.persona import catalog

    monkeypatch.setattr(catalog, "load_set", lambda _: object())
    monkeypatch.setenv(cli.LIVE_ENV, "1")
    command = ["persona", "run", "--set", "fixture", "--max-usd", "1",
               "--extractor-worker-class", "class-b"]
    assert cli.main(command if live else [*command, "--dry-run"]) == 2
    assert "requires the claude-code harness" in capsys.readouterr().err
    assert not class_host.auth


def test_single_class_usage_limit_propagates_without_saved_judge_error(
    codex_grade, class_host, monkeypatch
):
    from sew.judge import Judge, _score_one
    from sew.worker_classes import WorkerClassStop

    broker, _ = codex_grade
    select = class_host.worker_class_auth

    def auth(*args, **kwargs):
        binding = select(*args, **kwargs)
        return {
            **broker.auth(binding["harness"], provider=binding["provider"]),
            **binding,
        }

    monkeypatch.setattr(class_host, "worker_class_auth", auth)
    monkeypatch.setattr(
        judge_transport,
        "spawn_and_capture",
        lambda *args, **kwargs: ProcessOutcome(
            exit_code=1, stderr_tail="HTTP 429 Too Many Requests"
        ),
    )
    args = cli.build_parser().parse_args(
        ["bakeoff", "grade", "fixture", "--judge-worker-class", "class-b"]
    )
    args.worker_classes = cli._worker_class_options(args)
    model = cli._single_worker_transport(args, "judge", None)
    with pytest.raises(WorkerClassStop, match="judge role.*class-b: usage_limit"):
        _score_one(Judge("fixture", model), {}, {})
