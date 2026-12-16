import builtins
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import KEYS, SET_ID, WRITTEN, Transport, _profiles, _set
from sew import broker_auth, cli, judge_transport, live_harness
from sew.gap.judges import default_brief_judges
from sew.insight import catalog, grade, native, run
from sew.providers import CredentialResolver


ARM = "claude-native.research.cli"


@pytest.fixture
def collect_args(tmp_path, monkeypatch):
    _set(tmp_path)
    iset = catalog.load_set(SET_ID, tmp_path)
    monkeypatch.setattr(catalog, "load_set", lambda _: iset)
    monkeypatch.setenv(cli.LIVE_ENV, "1")
    return [
        "insight",
        "run",
        "--set",
        SET_ID,
        "--run",
        "fixture-run",
        "--state-root",
        str(tmp_path),
        "--questions",
        "Q1",
        "--arms",
        ARM,
    ]


@pytest.mark.parametrize("held", ["run", "set"])
def test_collect_waits_for_held_lock_and_zero_fails_fast(
    tmp_path, monkeypatch, collect_args, capsys, held
):
    root = run.runs_root(tmp_path)
    directory = root / (
        "fixture-run" if held == "run" else f".locks/{catalog.digest(SET_ID)}"
    )
    directory.mkdir(parents=True)
    waiting = threading.Event()
    calls = []

    def print_wait(line, **kwargs):
        builtins.print(line, **kwargs)
        waiting.set()

    def collect(profile, record, **kwargs):
        calls.append(record["question_id"])
        return {**record, "status": "ok"}

    monkeypatch.setattr(run, "print", print_wait, raising=False)
    monkeypatch.setattr(native, "harness_cell", collect)
    command = collect_args + ["--harness-auth", "account"]
    label = f"{held} {'fixture-run' if held == 'run' else SET_ID}"
    with ThreadPoolExecutor(max_workers=1) as pool:
        with run._run_lock(directory):
            assert cli.main(command + ["--lock-wait-seconds", "0"]) != 0
            assert capsys.readouterr().err.splitlines() == [
                f"sew: error: insight {label} is already active"
            ]
            queued = pool.submit(cli.main, command + ["--lock-wait-seconds", "5"])
            assert waiting.wait(timeout=3)
            assert not queued.done()
            assert calls == []
        assert queued.result(timeout=3) == 0
    assert calls == ["Q1"]
    assert capsys.readouterr().err.splitlines() == [f"Waiting for insight {label} lock"]


def test_grade_waits_for_a_collector_to_initialize_manifest(tmp_path, monkeypatch):
    run_dir = tmp_path / "fixture-run"
    run_dir.mkdir()
    monkeypatch.setenv(cli.LIVE_ENV, "1")
    waiting = threading.Event()
    monkeypatch.setattr(run, "print", lambda *a, **kw: waiting.set(), raising=False)

    def fake_grade(path, **kwargs):
        assert path == run_dir and (path / "manifest.json").is_file()
        return {"errors": []}

    monkeypatch.setattr(grade, "grade_run", fake_grade)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with run._run_lock(run_dir):
            queued = pool.submit(
                cli.main,
                [
                    "insight",
                    "grade",
                    "--run",
                    str(run_dir),
                    "--harness-auth",
                    "account",
                    "--lock-wait-seconds",
                    "5",
                ],
            )
            assert waiting.wait(timeout=3)
            assert not queued.done()
            run.write_json(run_dir / "manifest.json", {"set_id": SET_ID})
        assert queued.result(timeout=3) == 0
    assert not (run_dir.parent / ".locks").exists()


def test_lock_wait_retries_after_final_sleep(monkeypatch):
    now = 0.0
    attempts = []

    def flock(_fd, _operation):
        attempts.append(now)
        if now == 0:
            raise BlockingIOError

    def sleep(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr(run, "flock", flock)
    monkeypatch.setattr(run, "time", SimpleNamespace(monotonic=lambda: now, sleep=sleep))
    run._wait_for_lock(0, "fixture", "fixture busy", 0.05)
    assert attempts == [0, 0.05]


def test_run_set_path_waits_for_hold_to_settle(tmp_path, monkeypatch):
    _set(tmp_path)
    set_path = tmp_path / "catalogs" / "insight" / f"{SET_ID}.json"
    monkeypatch.setenv("SEW_STATE_ROOT", str(tmp_path))
    root = run.runs_root(tmp_path)
    sibling = root / "sibling"
    run.write_json(sibling / "manifest.json", {"set_id": SET_ID})
    ledger = sibling / "ledger.json"
    run.write_json(ledger, {"pending": {}})
    waiting = threading.Event()
    monkeypatch.setattr(run, "print", lambda *a, **kw: waiting.set(), raising=False)

    def execute(plan):
        assert plan["set_id"] == SET_ID
        assert Path(plan["run_dir"]).parent == root
        return {"executed": True}

    monkeypatch.setattr(run, "_execute_plan", execute)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with run.run_locks(sibling, SET_ID, wait_seconds=0):
            queued = pool.submit(run.run, set_path, lock_wait_seconds=5)
            assert waiting.wait(timeout=3)
            run.write_json(ledger, {"pending": None})
        assert queued.result(timeout=3) == {"executed": True}


def test_relative_run_path_uses_sibling_set_lock(tmp_path, monkeypatch):
    root = tmp_path / "runs"
    run_dir = root / "current"
    run_dir.mkdir(parents=True)
    set_lock = root / ".locks" / catalog.digest(SET_ID)
    set_lock.mkdir(parents=True)
    monkeypatch.chdir(run_dir)
    with run._run_lock(set_lock):
        with pytest.raises(run.InsightError, match=f"set {SET_ID} is already active"):
            with run.run_locks(Path("."), SET_ID, wait_seconds=0):
                pytest.fail("relative run path bypassed the held set lock")
    assert not Path(".locks").exists()


def test_initializing_named_run_takes_precedence_over_local_directory(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    Path("fixture-run").mkdir()
    named = run.runs_root(tmp_path) / "fixture-run"
    named.mkdir(parents=True)
    assert run.resolve_run("fixture-run", tmp_path, allow_initializing=True) == named
    assert run.resolve_run(
        "./fixture-run", tmp_path, allow_initializing=True
    ) == Path("fixture-run")


@pytest.mark.parametrize(
    "error", ["interrupted_submission", "interrupted_before_submission"]
)
@pytest.mark.parametrize("prepared_queries", [False, True])
def test_subscription_interruption_is_planned_and_archived(
    tmp_path, monkeypatch, collect_args, error, prepared_queries
):
    iset = catalog.load_set(SET_ID)
    # Topic preparation accepts HTTP profiles only. Seed a historical receipt to
    # exercise the recovery path without allowing a native CLI arm in that mode.
    arm_id = "tavily.search" if prepared_queries else ARM
    options = {
        "arms": [arm_id, "exa.search"],
        "question_ids": ["Q1"],
        "run_id": "fixture-run",
        "state_root": tmp_path,
        "harness_auth": "account",
    }
    run_dir = run.runs_root(tmp_path) / "fixture-run"
    previous = {
        "version": run.RUN_VERSION,
        "status": "error",
        "question_id": "Q1",
        "arm_id": arm_id,
        "cost": {"basis": "subscription", "usd": 0},
        "error_class": error,
        "uncertain_submission": error == "interrupted_submission",
    }
    current = run.cell_path(run_dir, "Q1", arm_id)
    run.write_json(current, previous)
    paid_path = run.cell_path(run_dir, "Q1", "exa.search")
    paid = {
        **previous,
        "arm_id": "exa.search",
        "cost": {"basis": "estimate", "usd": 0.05},
        "error_class": "interrupted_submission",
        "uncertain_submission": True,
    }
    run.write_json(paid_path, paid)
    plan = run.plan_run(iset, **options)
    assert {cell["arm_id"]: cell["done"] for cell in plan["cells"]} == {
        arm_id: False,
        "exa.search": True,
    }

    def collect(*args, **kwargs):
        (archive,) = (run_dir / "cell-history").glob("*/*/*.json")
        assert run.read_json(archive) == previous
        assert not current.exists()
        return {**previous, "status": "ok"}

    def prepare(profile, question):
        return catalog.placeholders(question, profile, plan["shared"], plan["run_date"]), None

    if prepared_queries:
        monkeypatch.setattr(run, "execute_cell", collect)
        with run._run_lock(run_dir):
            result = run.run(plan, progress=None, prepare_cell=prepare)
    else:
        monkeypatch.setattr(native, "harness_cell", collect)
        result = run.run(plan, progress=None)
    assert result["archived_interrupted_cells"] == 1
    assert run.read_json(current)["status"] == "ok"
    assert run.read_json(paid_path) == paid


@pytest.mark.usefixtures("agent_os_host")
def test_broker_arm_requires_provider_and_reports_served_calls(
    monkeypatch, collect_args, capsys
):
    monkeypatch.delenv("SEW_CLAUDE_BROKER_PROVIDER", raising=False)
    providers = []

    def credential(log_dir, *, model_id, provider):
        providers.append(provider)
        return broker_auth.BrokerClaudeEnv("fake-token", "fake-hash", "soon", provider)

    def spawn(*args, **kwargs):
        return _result("Synthetic answer.")

    monkeypatch.setattr(broker_auth, "claude_code_env", credential)
    monkeypatch.setattr(live_harness, "spawn_and_capture", spawn)
    command = collect_args + ["--harness-auth", "broker"]
    assert cli.main(command) != 0
    err = capsys.readouterr().err
    assert "--claude-broker-provider" in err and "SEW_CLAUDE_BROKER_PROVIDER" in err
    assert providers == []
    monkeypatch.setenv("SEW_CLAUDE_BROKER_PROVIDER", "fixture-provider")
    for resume in (False, True):
        if resume:
            monkeypatch.delenv("SEW_CLAUDE_BROKER_PROVIDER")
        assert cli.main(command) == 0
        # Progress precedes the JSON result on the first invocation.
        stdout = capsys.readouterr().out
        assert json.loads(stdout[stdout.index("{") :])["claude_calls_by_provider"] == {
            "fixture-provider": 1
        }
    assert providers == ["fixture-provider"]


@pytest.mark.usefixtures("agent_os_host")
def test_query_writer_provider_count_survives_resume(
    monkeypatch, tmp_path, collect_args, capsys
):
    broker_calls = []

    def credential(log_dir, *, model_id, provider, timeout_seconds):
        broker_calls.append(provider)
        return broker_auth.BrokerClaudeEnv("fake-token", "fake-hash", "soon", provider)

    monkeypatch.setattr(broker_auth, "claude_code_env", credential)
    monkeypatch.setattr(
        judge_transport,
        "spawn_and_capture",
        lambda *a, **kw: _result(json.dumps(WRITTEN)),
    )
    monkeypatch.setattr(run, "UrllibTransport", Transport)
    monkeypatch.setattr(
        run, "CredentialResolver", lambda: CredentialResolver(environ=KEYS)
    )
    command = [
        *collect_args[:-1],
        "parallel.search",
        "--profile-dir",
        str(_profiles(tmp_path)),
        "--extractor-model",
        "writer",
        "--harness-auth",
        "broker",
        "--claude-broker-provider",
        "claude-code",
    ]

    def unavailable_auth(*args, **kwargs):
        pytest.fail("a cached writer must not probe auth")

    for resume in (False, True):
        if resume:
            monkeypatch.setattr(broker_auth, "auth_source", unavailable_auth)
        assert cli.main(command) == 0
        stdout = capsys.readouterr().out
        summary = json.loads(stdout[stdout.index("{") :])
        assert summary["claude_calls_by_provider"] == {"claude-code": 1}
    assert broker_calls == ["claude-code"]


def _result(text, *, is_error=False, **fields):
    return live_harness.ProcessOutcome(
        events=[
            {
                "event": {
                    "type": "result",
                    "subtype": "success",
                    "result": text,
                    "is_error": is_error,
                    **fields,
                }
            }
        ],
        exit_code=int(is_error),
    )


@pytest.mark.usefixtures("agent_os_host")
def test_gap_claude_judge_uses_default_broker_provider(monkeypatch):
    monkeypatch.setenv("SEW_CLAUDE_BROKER_PROVIDER", "insight-only")
    monkeypatch.delenv("SEW_GAP_JUDGES", raising=False)

    def credential(log_dir, *, model_id, provider, timeout_seconds):
        assert provider is None
        return broker_auth.BrokerClaudeEnv("fake-token", "fake-hash", "soon", "default")

    response = {"dimensions": {"accuracy": {"score": 1, "reason": "Fixture"}}}
    monkeypatch.setattr(broker_auth, "claude_code_env", credential)
    monkeypatch.setattr(
        judge_transport, "spawn_and_capture", lambda *a, **kw: _result(json.dumps(response))
    )
    transport = default_brief_judges(None, second_judge_model="codex-test")[0].transport
    assert transport({}) == response
    assert transport.broker_provider == "default"


@pytest.mark.usefixtures("agent_os_host")
@pytest.mark.parametrize("provider", [None, "topic-provider"])
def test_topic_broker_request_identity_matches_transport(monkeypatch, provider):
    monkeypatch.setenv("SEW_CLAUDE_BROKER_PROVIDER", "insight-only")
    requested = []

    def credential(log_dir, *, model_id, provider, timeout_seconds):
        requested.append(provider)
        return broker_auth.BrokerClaudeEnv(
            "fake-token", "fake-hash", "soon", provider or "default"
        )

    monkeypatch.setattr(broker_auth, "claude_code_env", credential)
    monkeypatch.setattr(
        judge_transport, "spawn_and_capture", lambda *a, **kw: _result('{"ok": true}')
    )
    args = SimpleNamespace(
        extractor_harness="codex",
        judge_harness="claude-code",
        harness_auth="broker",
        claude_broker_provider=provider,
        judge_timeout_seconds=10,
    )
    _, judge = cli._topic_model_factories(args, "fixture-extractor", "fixture-judge")
    identity = grade._request_identity(judge(), require_provider=False)
    monkeypatch.setenv("SEW_CLAUDE_BROKER_PROVIDER", "changed-insight-provider")
    if provider is None:
        with pytest.raises(catalog.InsightError, match="requires a provider on the transport"):
            grade._request_identity(judge())
    assert judge()({}) == {"ok": True}
    assert requested == [identity["broker_provider"]] == [provider]


@pytest.mark.parametrize("commands", ["roles", "codex"])
@pytest.mark.usefixtures("agent_os_host")
def test_grade_provider_preflight(
    monkeypatch, tmp_path, insight_helpers, capsys, commands
):
    plan, _ = insight_helpers.run(tmp_path)
    monkeypatch.setenv(cli.LIVE_ENV, "1")
    monkeypatch.delenv("SEW_CLAUDE_BROKER_PROVIDER", raising=False)
    command = [
        "insight",
        "grade",
        "--run",
        plan["run_dir"],
        "--harness-auth",
        "broker",
        "--extractor-model",
        "extractor",
        "--judge-model",
        "judge",
    ]
    seen = []

    def fake_grade(run_dir, *, extractor, judge, **kwargs):
        seen.append(
            (extractor().claude_broker_provider, judge().claude_broker_provider)
        )
        return {"errors": []}

    monkeypatch.setattr(grade, "grade_run", fake_grade)
    if commands == "roles":
        command += ["--judge-harness", "codex"]
        assert cli.main(command) != 0
        err = capsys.readouterr().err
        assert "--claude-broker-provider" in err and "SEW_CLAUDE_BROKER_PROVIDER" in err
        assert not seen
        monkeypatch.setenv("SEW_CLAUDE_BROKER_PROVIDER", "fixture-provider")
        assert cli.main(command) == 0
        assert seen == [("fixture-provider", None)]
    else:
        command += ["--extractor-harness", "codex", "--judge-harness", "codex"]
        monkeypatch.setenv("SEW_CLAUDE_BROKER_PROVIDER", "fixture-provider")
        assert cli.main(command) == 0
        assert seen == [(None, None)]
        assert cli.main(command + ["--claude-broker-provider", "claude-code"]) != 0
        assert len(seen) == 1


def test_cli_grade_usage_limit_preserves_checkpoint_and_resumes(
    monkeypatch, tmp_path, insight_helpers, capsys
):
    plan, _ = insight_helpers.run(tmp_path)
    run_dir = Path(plan["run_dir"])
    iset = catalog.load_set(plan["set_id"], tmp_path)
    monkeypatch.setattr(grade, "load_set", lambda *_: iset)
    monkeypatch.setattr(grade, "_default_capture", insight_helpers.pages.__getitem__)
    monkeypatch.setenv(cli.LIVE_ENV, "1")
    payloads = []
    model = insight_helpers.model([])

    def spawn(*args, prompt, **kwargs):
        payload = json.loads(prompt.split("\n", 1)[1])
        payloads.append(payload)
        if len(payloads) == 2:
            return _result(
                "You've hit your weekly limit · resets 11am (UTC)",
                is_error=True,
                api_error="usage_limit_reached",
            )
        return _result(json.dumps(model(payload)))

    monkeypatch.setattr(judge_transport, "spawn_and_capture", spawn)
    command = [
        "insight",
        "grade",
        "--run",
        str(run_dir),
        "--harness-auth",
        "account",
        "--extraction",
        "extract-v1",
        "--workers",
        "1",
        "--seed",
        "7",
    ]
    assert cli.main(command) != 0
    stopped = capsys.readouterr()
    assert not stopped.out
    (line,) = stopped.err.splitlines()
    assert "subscription limit reached (resets 11am (UTC))" in line
    assert "same command to resume the grade" in line
    assert len(payloads) == 2
    meta = run_dir / "grading" / "grading.json"
    saved = run.read_json(meta)
    assert saved["incomplete_questions"] == []
    assert saved["grading_cost"]["by_role"]["extractor"]["calls"] == 1
    assert "in_progress" not in saved["grading_cost"]
    (checkpoint,) = (run_dir / "grading" / "extract").glob("*/*.json")
    earlier = checkpoint.read_bytes()
    assert cli.main(command) == 0
    assert checkpoint.read_bytes() == earlier
    assert payloads[2] == payloads[1]
    assert run.read_json(meta)["incomplete_questions"] == []


def test_usage_stop_finishes_running_call_without_starting_queued_calls(
    tmp_path, monkeypatch, insight_helpers
):
    plan, _ = insight_helpers.run(tmp_path)
    run_dir = Path(plan["run_dir"])
    model = insight_helpers.model([])
    arrived = threading.Barrier(2, timeout=5)
    paused = threading.Event()
    describe = grade._describe
    lock = threading.Lock()
    calls = []

    def describe_call(instance):
        if instance.last_error == "usage_limit":
            paused.set()
        return describe(instance)

    def spawn(*args, prompt, **kwargs):
        payload = json.loads(prompt.split("\n", 1)[1])
        with lock:
            calls.append(payload)
            ordinal = len(calls)
        arrived.wait()
        if ordinal == 1:
            assert paused.wait(timeout=5)
            return _result(json.dumps(model(payload)))
        return _result("API Error: 429", is_error=True)

    monkeypatch.setattr(judge_transport, "spawn_and_capture", spawn)
    monkeypatch.setattr(grade, "_describe", describe_call)

    def transport():
        return judge_transport.HarnessJudgeTransport(
            harness_auth="account", contract="json"
        )

    with pytest.raises(grade.GradeUsageLimit, match="same command to resume"):
        grade.grade_run(
            run_dir,
            extractor=transport,
            judge=transport,
            set_root=tmp_path,
            extraction_version="extract-v1",
            workers=2,
            progress=None,
        )
    assert len(calls) == 2
    assert len(list((run_dir / "grading" / "extract").glob("*/*.json"))) == 1
    saved = run.read_json(run_dir / "grading" / "grading.json")
    assert saved["incomplete_questions"] == []
    assert saved["grading_cost"]["by_role"]["extractor"]["calls"] == 1


def test_extract_v2_citation_retry_usage_limit_leaves_no_checkpoint(
    tmp_path, monkeypatch, insight_helpers
):
    plan, _ = insight_helpers.run(tmp_path, arms=["exa.search"], question_ids=["Q1"])
    run_dir = Path(plan["run_dir"])
    payloads = []
    model = insight_helpers.model([])

    def spawn(*args, prompt, **kwargs):
        payload = json.loads(prompt.split("\n", 1)[1])
        payloads.append(payload)
        if len(payloads) == 1:
            assert payload["sources"]
            return _result(
                json.dumps({"claims": [{"text": "Uncited claim", "source": None}]})
            )
        if len(payloads) == 2:
            assert "Retry:" in payload["instructions"]
            return _result("", is_error=True, api_error="usage_limit_reached")
        return _result(json.dumps(model(payload)))

    monkeypatch.setattr(judge_transport, "spawn_and_capture", spawn)

    def transport():
        return judge_transport.HarnessJudgeTransport(
            harness_auth="account", contract="json"
        )

    def attempt():
        return grade.grade_run(
            run_dir,
            extractor=transport,
            judge=transport,
            set_root=tmp_path,
            capture=insight_helpers.pages.__getitem__,
            extraction_version="extract-v2",
            extract_mode="per-cell",
            workers=1,
            progress=None,
        )

    with pytest.raises(grade.GradeUsageLimit, match="same command to resume"):
        attempt()
    assert len(payloads) == 2
    extracts = run_dir / "grading" / "extract"
    assert list(extracts.glob("*/*.json")) == []
    attempt()
    assert payloads[2] == payloads[0]
    (checkpoint,) = extracts.glob("*/*.json")
    assert {claim["url"] for claim in run.read_json(checkpoint)["claims"]} == {
        source["url"] for source in payloads[0]["sources"]
    }


@pytest.mark.parametrize(
    "outcome, reset",
    [
        (_result("API Error: 429", is_error=True), None),
        (_result("", is_error=True, api_error_status=429), None),
        (_result("", is_error=True, errors=['{"type":"rate_limit_error"}']), None),
        (
            live_harness.ProcessOutcome(
                exit_code=1,
                events=[
                    {
                        "event": {
                            "type": "rate_limit_event",
                            "rate_limit_info": {
                                "status": "rejected",
                                "resetsAt": 1893456000,
                            },
                        }
                    }
                ],
            ),
            "2030-01-01T00:00:00+00:00",
        ),
    ],
)
def test_claude_transport_classifies_documented_limit_forms(
    monkeypatch, outcome, reset
):
    monkeypatch.setattr(judge_transport, "spawn_and_capture", lambda *a, **kw: outcome)
    transport = judge_transport.HarnessJudgeTransport(harness_auth="account")
    with pytest.raises(
        judge_transport.ClaudeUsageLimit, match="^usage_limit$"
    ) as caught:
        transport({})
    assert caught.value.reset_at == reset
    assert transport.attempts == 0


def test_claude_transport_does_not_pause_on_unrelated_429(monkeypatch):
    outcome = _result("tool failed after proxy reported HTTP 429", is_error=True)
    outcome.stderr_tail = "HTTP 429 from unrelated tool"
    monkeypatch.setattr(judge_transport, "spawn_and_capture", lambda *a, **kw: outcome)
    transport = judge_transport.HarnessJudgeTransport(harness_auth="account")
    with pytest.raises(judge_transport.JudgeTransportError) as caught:
        transport({})
    assert not isinstance(caught.value, judge_transport.ClaudeUsageLimit)
