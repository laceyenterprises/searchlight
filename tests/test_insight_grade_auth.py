import hashlib
import json
import threading
from collections import Counter

import pytest

from sew import broker_auth, cli, judge_transport
from sew.insight import grade
from sew.insight.catalog import InsightSet
from sew.insight.run import read_json, write_json
from sew.judge_transport import JudgeTransportError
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
        self.auth_source = harness_auth
        self.broker_provider = options.get("claude_broker_provider")

    def __call__(self, payload):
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
    monkeypatch.setattr(cli, "HarnessJudgeTransport", judge_transport.HarnessJudgeTransport)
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
        assert "harness_auth_failed" in message and "Restore the model sign-in" in message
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
