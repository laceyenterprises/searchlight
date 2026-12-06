"""GAP judge model pins: flags, manifests and the shared-judges refusal (stub transports, offline)."""

import json
from pathlib import Path
import shutil
from types import SimpleNamespace

import pytest
import yaml

from sew.cli import build_parser
from sew.gap.calibrate import calibrate, load_calibration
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
    _write(directory / "run.json", dict(status="succeeded", metrics_ref="metrics/metrics.json"))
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
        ["gap", "run", "--harness", "codex", "--model", "m", "--arm", "floor", *flags]
    )
    calibrate_args = parser.parse_args(["gap", "calibrate", "--harness", "codex", "--model", "m", *flags])
    for args in (run_args, calibrate_args):
        assert (args.judge_model, args.second_judge_model) == ("claude-opus-5-5", "gpt-6.1-sol")
    assert parser.parse_args(["gap", "calibrate", "--harness", "codex", "--model", "m"]).judge_model is None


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
        run(**run_kwargs, judge_model="claude-opus-5-5", second_judge_model="gpt-6.1-terra")
    # An unpinned battery differs from a pinned calibration too.
    with pytest.raises(RunnerError, match="unrecorded.*share judges"):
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


def test_no_flag_keeps_the_harness_default_and_records_the_warning(battery):
    calibration_kwargs, run_kwargs, _ = battery
    record, _ = calibrate(**calibration_kwargs)
    assert [(j["judge_id"], j["model_id"], j["model_origin"]) for j in record["judges"]] == [
        ("claude-code", "unrecorded", "unrecorded"),
        ("codex", "unrecorded", "unrecorded"),
    ]
    assert len(record["judge_warnings"]) == 2
    assert all("not pinned" in w and "unrecorded" in w for w in record["judge_warnings"])
    state, _ = run(**run_kwargs)  # same unrecorded judges: today's behaviour
    assert state["judges"] == record["judges"] and state["judge_warnings"] == record["judge_warnings"]
    # The transports were built without a model, as before.
    assert [j.transport.model_id for j in default_brief_judges(None)] == [None, None]


def test_no_flag_records_the_model_the_harness_reports(tmp_path):
    home = tmp_path / "codex-home"
    home.mkdir()
    (home / "config.toml").write_text('model = "gpt-6.1-sol"\n')
    manifest = judge_manifest(default_brief_judges(None), {"CODEX_HOME": str(home)})
    assert [(j["judge_id"], j["model_id"]) for j in manifest["judges"]] == [
        ("claude-code", "unrecorded"),
        ("codex", "gpt-6.1-sol"),
    ]
    assert manifest["judges"][1]["model_origin"] == "codex_config:top_level"
    assert len(manifest["judge_warnings"]) == 2


def test_calibration_without_a_judge_record_is_compared_with_a_warning(battery):
    calibration_kwargs, run_kwargs, tmp_path = battery
    _, path = calibrate(**calibration_kwargs)
    record = json.loads(path.read_text())
    del record["judges"], record["judge_warnings"]
    path.write_text(json.dumps(record))
    state, _ = run(**run_kwargs, judge_model="claude-opus-5-5", second_judge_model="gpt-6.1-sol")
    assert any("predates judge recording" in w for w in state["judge_warnings"])


def test_code_only_battery_records_no_judges(battery):
    # Code tasks are graded by their verifier; no brief judge runs.
    assert judge_manifest([]) == {"judges": [], "judge_warnings": []}
