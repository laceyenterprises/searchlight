"""GAP judge model pins: flags, manifests and the shared-judges refusal (stub transports, offline)."""

import json
from pathlib import Path
import shutil
from types import SimpleNamespace

import pytest
import yaml

from sew.cli import build_parser
from sew.gap.calibrate import CalibrationError, calibrate, load_calibration
from sew.gap.judges import default_brief_judges, judge_manifest
from sew.gap.runner import run
from sew.judge import Judge
from sew.runner import RunnerError
from test_bakeoff_report import PRICES

USAGE = dict(
    input=100,
    cached_input=200,
    output=30,
    reasoning=10,
    total_billable=340,
    accounting_source="measured",
)


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def _execute(config, output):
    directory = output / config.run_id_override
    _write(
        directory / "run.json",
        dict(
            status="succeeded",
            metrics_ref="metrics/metrics.json",
            harness_id=config.harness_id,
            task_id=config.task_id,
            provider_id=config.provider_id,
        ),
    )
    _write(directory / "metrics/metrics.json", dict(token_usage=USAGE))
    _write(
        directory / "artifacts/spawn-metadata.json",
        dict(
            model_id=config.model_id,
            arm_audit=dict(contaminated=False),
            process=dict(provider_calls=0),
        ),
    )
    return SimpleNamespace(bundle_dir=directory)


def _grader(task, directory, root, wheelhouse, judges):
    return dict(outcome="pass" if "-ceiling-" in directory.name else "fail")


def _stub(judge_id, model_id=None, origin="explicit"):
    transport = SimpleNamespace(model_id=model_id, model_id_origin=origin if model_id else None)
    return Judge(judge_id, transport)


def _pair(primary, second):
    return [_stub("claude-code", primary), _stub("codex", second)]


def _interrupt_at_ceiling(config, output):
    if config.provider_id == "ceiling":
        raise KeyboardInterrupt
    return _execute(config, output)


@pytest.fixture(autouse=True)
def isolated_codex_home(tmp_path, monkeypatch):
    # No host codex config: an unpinned codex judge reports no model.
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex-home"))
    monkeypatch.delenv("SEW_GAP_JUDGES", raising=False)


@pytest.fixture
def battery(tmp_path):
    root = tmp_path / "module"
    golden = Path(__file__).parent / "fixtures/gap"
    shutil.copytree(golden, root / "catalogs/gap")
    tasks = [t for t in json.loads((golden / "tasks.json").read_text()) if t["id"] == "golden-decision-brief"]
    (root / "catalogs/gap/tasks.yaml").write_text(
        yaml.safe_dump(
            dict(schema_version=1, catalog_id="gap-test", authoring_policy="synthetic", tasks=tasks)
        )
    )
    calibration_kwargs = dict(
        harness="claude-code",
        model="claude-sonnet-5",
        root=root,
        state_root=tmp_path / "state",
        execute=_execute,
        grader=_grader,
    )
    run_kwargs = dict(
        harness="claude-code",
        model="claude-sonnet-5",
        root=root,
        state_root=tmp_path / "state",
        arms=["floor", "ceiling"],
        reps=1,
        execute=_execute,
        grader=_grader,
        price_table=PRICES,
    )
    return calibration_kwargs, run_kwargs, tmp_path


def test_flags_reach_the_transport_model_id():
    first, second = default_brief_judges(None, "claude-opus-5-5", "gpt-6.1-sol")
    assert [j.judge_id for j in (first, second)] == ["claude-code", "codex"]
    assert first.transport.model_id == "claude-opus-5-5"
    assert second.transport.model_id == "gpt-6.1-sol"
    assert first.transport.model_id_origin == second.transport.model_id_origin == "explicit"


def test_flag_validation(monkeypatch):
    with pytest.raises(ValueError, match="--judge-model"):
        default_brief_judges(None, "bad model; rm")
    monkeypatch.setenv("SEW_GAP_JUDGES", "claude-code")
    with pytest.raises(ValueError, match="--second-judge-model"):
        default_brief_judges(None, None, "gpt-6.1-sol")
    assert default_brief_judges(None, "claude-opus-5-5")[0].transport.model_id == "claude-opus-5-5"


def test_cli_flags_are_parsed_on_run_and_calibrate():
    parser = build_parser()
    flags = ["--judge-model", "claude-opus-5-5", "--second-judge-model", "gpt-6.1-sol"]
    run_args = parser.parse_args(
        [
            "gap",
            "run",
            "--harness",
            "codex",
            "--model",
            "m",
            "--arm",
            "floor",
            *flags,
            "--allow-unverified-judges",
        ]
    )
    calibrate_args = parser.parse_args(
        ["gap", "calibrate", "--harness", "codex", "--model", "m", *flags]
    )
    for args in (run_args, calibrate_args):
        assert (args.judge_model, args.second_judge_model) == (
            "claude-opus-5-5",
            "gpt-6.1-sol",
        )
    assert run_args.allow_unverified_judges
    assert (
        parser.parse_args(
            ["gap", "calibrate", "--harness", "codex", "--model", "m"]
        ).judge_model
        is None
    )


def test_calibration_and_battery_manifests_record_the_judge_models(battery):
    calibration_kwargs, run_kwargs, _ = battery
    pins = dict(judge_model="claude-opus-5-5", second_judge_model="gpt-6.1-sol")
    record, _ = calibrate(**calibration_kwargs, **pins)
    expected = [
        dict(judge_id="claude-code", model_id="claude-opus-5-5", model_origin="explicit"),
        dict(judge_id="codex", model_id="gpt-6.1-sol", model_origin="explicit"),
    ]
    assert record["judges"] == expected and record["judge_warnings"] == []
    assert load_calibration(calibration_kwargs["state_root"], "claude-code", "claude-sonnet-5")["judges"] == expected
    state, path = run(**run_kwargs, **pins)
    assert state["judges"] == expected and state["judge_warnings"] == []
    assert json.loads((path / "runner-state.json").read_text())["judges"] == expected


def test_battery_with_different_judges_is_refused(battery):
    calibration_kwargs, run_kwargs, tmp_path = battery
    calibrate(**calibration_kwargs, judge_model="claude-opus-5-5", second_judge_model="gpt-6.1-sol")
    with pytest.raises(RunnerError, match=r"claude-code=claude-opus-5-4.*claude-code=claude-opus-5-5.*share judges"):
        run(**run_kwargs, judge_model="claude-opus-5-4", second_judge_model="gpt-6.1-sol")
    with pytest.raises(RunnerError, match=r"codex=gpt-6\.1-terra.*share judges"):
        run(
            **run_kwargs,
            judge_model="claude-opus-5-5",
            second_judge_model="gpt-6.1-terra",
        )
    with pytest.raises(RunnerError, match="unrecorded.*--allow-unverified-judges"):
        run(**run_kwargs)
    # Refused before any state is written.
    assert not (tmp_path / "gap").exists() and not list((tmp_path / "state").glob("gap/runs/*"))


def test_resume_with_different_judges_is_refused(battery):
    calibration_kwargs, run_kwargs, tmp_path = battery
    pins = dict(judge_model="claude-opus-5-5", second_judge_model="gpt-6.1-sol")
    calibrate(**calibration_kwargs, **pins)
    destination = tmp_path / "battery"
    run(**run_kwargs, **pins, run_root=destination)
    runner_state = destination / "runner-state.json"
    state = json.loads(runner_state.read_text())
    state["judges"][0]["model_id"] = "claude-opus-5-4"
    runner_state.write_text(json.dumps(state))
    with pytest.raises(RunnerError, match="differ from run judges"):
        run(**run_kwargs, **pins, run_root=destination, resume=True)


@pytest.fixture
def interrupted_battery(battery):
    calibration_kwargs, run_kwargs, tmp_path = battery
    pins = dict(judge_model="claude-opus-5-5", second_judge_model="gpt-6.1-sol")
    _, calibration_path = calibrate(**calibration_kwargs, **pins)
    run_kwargs["run_root"] = tmp_path / "battery"

    with pytest.raises(KeyboardInterrupt):
        run(**(run_kwargs | {"execute": _interrupt_at_ceiling}), **pins)
    runner_state = run_kwargs["run_root"] / "runner-state.json"
    assert len(json.loads(runner_state.read_text())["entries"]) == 1
    return run_kwargs, pins, calibration_path, runner_state


@pytest.mark.parametrize("legacy_judges", [None, []])
def test_resume_without_recorded_brief_judges_is_refused(interrupted_battery, legacy_judges):
    run_kwargs, pins, calibration_path, runner_state = interrupted_battery
    calibration = json.loads(calibration_path.read_text())
    del calibration["judges"], calibration["judge_warnings"]
    _write(calibration_path, calibration)
    state = json.loads(runner_state.read_text())
    state["calibration"] = calibration
    del state["judges"], state["judge_warnings"]
    if legacy_judges is not None:
        state["judges"] = legacy_judges
    _write(runner_state, state)

    with pytest.raises(RunnerError, match="without recorded judges"):
        run(**run_kwargs, **pins, resume=True)
    assert json.loads(runner_state.read_text()) == state


def test_resume_requires_the_same_pin_origin(interrupted_battery, tmp_path, monkeypatch):
    run_kwargs, pins, _, runner_state = interrupted_battery
    home = tmp_path / "codex-config"
    home.mkdir()
    (home / "config.toml").write_text(f'model = "{pins["second_judge_model"]}"\n')
    monkeypatch.setenv("CODEX_HOME", str(home))
    before = json.loads(runner_state.read_text())
    unpinned = dict(judge_model=pins["judge_model"])

    with pytest.raises(RunnerError, match="judge model origins differ"):
        run(**run_kwargs, **unpinned, resume=True)
    assert json.loads(runner_state.read_text()) == before

    run(**run_kwargs, **pins, resume=True)
    after = json.loads(runner_state.read_text())
    assert len(after["entries"]) == 2
    assert after["judges"] == before["judges"]
    assert after["judge_warnings"] == before["judge_warnings"] == []


def test_no_flag_keeps_the_harness_default_and_records_the_warning(battery):
    calibration_kwargs, _, _ = battery
    record, _ = calibrate(**calibration_kwargs)
    assert [
        (j["judge_id"], j["model_id"], j["model_origin"]) for j in record["judges"]
    ] == [
        ("claude-code", "unrecorded", "unrecorded"),
        ("codex", "unrecorded", "unrecorded"),
    ]
    assert len(record["judge_warnings"]) == 2
    assert all(
        "not pinned" in w and "unrecorded" in w for w in record["judge_warnings"]
    )
    # The transports were built without a model, as before.
    assert [j.transport.model_id for j in default_brief_judges(None)] == [None, None]


def test_config_model_is_enforced_after_battery_compatibility_check(battery, monkeypatch):
    calibration_kwargs, run_kwargs, tmp_path = battery
    home = tmp_path / "codex-home"
    home.mkdir()
    config = home / "config.toml"
    config.write_text('model = "gpt-6.1-sol"\n')
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setattr("sew.judge_transport.resolve_binary", lambda *_: "codex")
    spawned_models = []

    def spawn(argv, *, cwd, **kwargs):
        spawned_models.append(argv[argv.index("--model") + 1])
        (cwd / "last.txt").write_text('{"dimensions": {}}')
        return SimpleNamespace(events=[], budget_killed=False, timed_out=False, exit_code=0)

    def grade(task, directory, root, wheelhouse, judges):
        config.write_text('model = "gpt-6.1-terra"\n')
        response = judges[1].transport({})
        assert response == {"dimensions": {}}
        return _grader(task, directory, root, wheelhouse, judges)

    pins = dict(judge_model="claude-opus-5-5", harness_auth="account")
    calibration, _ = calibrate(**calibration_kwargs, **pins, reps=1)
    monkeypatch.setattr("sew.judge_transport.spawn_and_capture", spawn)
    state, _ = run(**(run_kwargs | {"grader": grade}), **pins)

    assert spawned_models == ["gpt-6.1-sol", "gpt-6.1-sol"]
    assert state["judges"] == calibration["judges"]
    assert state["judges"][1] == dict(
        judge_id="codex", model_id="gpt-6.1-sol", model_origin="codex_config:top_level"
    )
    assert len(state["judge_warnings"]) == 1
    assert "pinned from codex_config:top_level" in state["judge_warnings"][0]


def test_calibration_without_a_judge_record_is_compared_with_a_warning(battery):
    calibration_kwargs, run_kwargs, _ = battery
    _, path = calibrate(**calibration_kwargs)
    record = json.loads(path.read_text())
    del record["judges"], record["judge_warnings"]
    path.write_text(json.dumps(record))
    pins = dict(judge_model="claude-opus-5-5", second_judge_model="gpt-6.1-sol")
    with pytest.raises(RunnerError, match="calibration has no recorded judges"):
        run(**run_kwargs, **pins)
    state, path = run(**run_kwargs, **pins, allow_unverified_judges=True)
    assert any(
        "calibration has no recorded judges" in w for w in state["judge_warnings"]
    )
    resumed, _ = run(**run_kwargs, **pins, resume=True, run_root=path)
    assert resumed["judge_warnings"] == state["judge_warnings"]


def test_unknown_default_requires_override_for_new_battery_and_prevents_resume(battery):
    calibration_kwargs, run_kwargs, tmp_path = battery
    judges = _pair(None, "gpt-6.1-sol")
    primary = judges[0].transport
    defaults_used = []

    def grade(task, directory, root, wheelhouse, judges):
        defaults_used.append(judges[0].transport.simulated_default)
        return _grader(task, directory, root, wheelhouse, judges)

    primary.simulated_default = "default-at-calibration"
    calibrate(**(calibration_kwargs | {"grader": grade}), judges=judges, reps=1)
    primary.simulated_default = "default-at-battery-start"
    run_kwargs.update(run_root=tmp_path / "battery", grader=grade, judges=judges)
    with pytest.raises(RunnerError, match="compatibility.*unverified.*claude-code"):
        run(**run_kwargs)
    assert not run_kwargs["run_root"].exists()
    assert defaults_used == ["default-at-calibration"] * 2

    with pytest.raises(RunnerError, match="differ from calibration judges"):
        run(
            **(run_kwargs | {"judges": _pair(None, "gpt-6.1-terra")}),
            allow_unverified_judges=True,
        )
    with pytest.raises(KeyboardInterrupt):
        run(
            **(run_kwargs | {"execute": _interrupt_at_ceiling}),
            allow_unverified_judges=True,
        )
    state_path = run_kwargs["run_root"] / "runner-state.json"
    before = state_path.read_bytes()
    state = json.loads(before)
    assert len(state["entries"]) == 1
    assert any(
        "compatibility" in w and "unverified" in w and "--allow-unverified-judges" in w
        for w in state["judge_warnings"]
    )

    primary.simulated_default = "default-after-interruption"
    with pytest.raises(RunnerError, match="cannot resume.*unrecorded for claude-code"):
        run(**run_kwargs, resume=True, allow_unverified_judges=True)
    assert state_path.read_bytes() == before
    assert defaults_used == ["default-at-calibration"] * 2 + [
        "default-at-battery-start"
    ]


@pytest.mark.parametrize("scenario", ["changed", "legacy", "unrecorded", "same"])
def test_interrupted_brief_calibration_requires_provenance_to_reuse_grades(
    battery, scenario
):
    calibration_kwargs, _, _ = battery
    primary = None if scenario == "unrecorded" else "claude-opus-5-5"
    judges = _pair(primary, "gpt-6.1-sol")
    with pytest.raises(KeyboardInterrupt):
        calibrate(
            **(calibration_kwargs | {"execute": _interrupt_at_ceiling}),
            judges=judges,
            reps=1,
        )
    runs_root = calibration_kwargs["state_root"] / "gap/calibration-runs"
    interrupted = next(runs_root.iterdir())
    (checkpoint,) = interrupted.glob("*.calibration.json")
    saved = json.loads(checkpoint.read_bytes())
    original_dir = Path(saved["cell"]["run_dir"])
    outcome_path = original_dir / "evaluations/calibration-outcome.json"
    original_grade = outcome_path.read_bytes()
    assert saved["judges"] == judge_manifest(judges)["judges"]
    assert saved["cell"]["outcome"] == json.loads(original_grade)["outcome"]
    if scenario == "legacy":
        del saved["judges"]
        _write(checkpoint, saved)
    elif scenario == "changed":
        judges = _pair("claude-opus-5-4", "gpt-6.1-sol")

    if scenario == "same":
        record, _ = calibrate(
            **calibration_kwargs, judges=judges, reps=1, resume=interrupted.name
        )
        (floor,) = record["tasks"][0]["floor"]["cells"]
        assert floor["reused"] and Path(floor["run_dir"]) == original_dir
        assert record["judges"] == saved["judges"]
    else:
        error = {
            "changed": "differ from calibration checkpoint judges",
            "legacy": "without recorded judges",
            "unrecorded": "unrecorded for claude-code",
        }[scenario]
        with pytest.raises(CalibrationError, match=error):
            calibrate(
                **calibration_kwargs, judges=judges, reps=1, resume=interrupted.name
            )
        assert list(runs_root.iterdir()) == [interrupted]
    assert outcome_path.read_bytes() == original_grade


@pytest.mark.parametrize("malformed_judges", [[None], {"judge_id": "claude-code"}])
def test_brief_calibration_skips_malformed_judge_checkpoint(battery, malformed_judges):
    calibration_kwargs, _, _ = battery
    judges = _pair("claude-opus-5-5", "gpt-6.1-sol")
    original, _ = calibrate(**calibration_kwargs, judges=judges, reps=1)
    runs_root = calibration_kwargs["state_root"] / "gap/calibration-runs"
    original_run = next(runs_root.iterdir())
    (original_floor,) = original["tasks"][0]["floor"]["cells"]
    (original_ceiling,) = original["tasks"][0]["ceiling"]["cells"]
    for checkpoint in original_run.glob("*.calibration.json"):
        saved = json.loads(checkpoint.read_bytes())
        if saved["cell"]["run_dir"] == original_floor["run_dir"]:
            saved["judges"] = malformed_judges
            _write(checkpoint, saved)
            break
    else:
        pytest.fail("floor checkpoint was not written")

    resumed, _ = calibrate(
        **calibration_kwargs, judges=judges, reps=1, resume=original_run.name
    )

    (floor,) = resumed["tasks"][0]["floor"]["cells"]
    (ceiling,) = resumed["tasks"][0]["ceiling"]["cells"]
    assert floor["run_dir"] != original_floor["run_dir"]
    assert ceiling["reused"] and ceiling["run_dir"] == original_ceiling["run_dir"]


def test_code_only_battery_records_no_judges(battery):
    # Code tasks are graded by their verifier; no brief judge runs.
    assert judge_manifest([]) == {"judges": [], "judge_warnings": []}
