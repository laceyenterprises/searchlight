"""Exercise the work-unit command with a local Codex CLI fixture."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from sew.judge_transport import HarnessJudgeTransport, JudgeTransportError
from sew.kernel.contract import read_json, unit_id, validate, write_bundle
from sew.kernel.codex_auth import CodexUnitAuth
from sew.kernel.runner import RunnerStop, _report_adapter_error, code_ref, execute_program

ROOT = Path(__file__).resolve().parents[1]
AUTH = {
    "auth_mode": "chatgpt",
    "OPENAI_API_KEY": "fixture-embedded-key",
    "tokens": {
        "access_token": "fixture-access",
        "refresh_token": "fixture-refresh",
        "id_token": "fixture-id",
    },
}
REPLY = {"present": {"café": 1}}
APPROVAL_HINT = (
    "Resume with `codex exec resume`. Disable approval prompts with "
    """--config 'approval_policy="never"'."""
)
STUB = """
import json
import os
import stat
import sys
from pathlib import Path

args = sys.argv[1:]
assert args[:2] == ["exec", "--json"]
assert args[-1] == "-"
approval = 'approval_policy="never"'
assert args.count(approval) == 1
assert args[args.index(approval) - 1] == "-c"
assert args[args.index("--sandbox") + 1] == "read-only"
assert args[args.index("--model") + 1] == "fixture-model"
assert "WORK_UNIT_CODEX_AUTH_JSON" not in os.environ
assert "CODEX_API_KEY" not in os.environ
assert os.environ["HTTPS_PROXY"] == "fixture-proxy"
path = Path(os.environ["CODEX_HOME"]) / "auth.json"
assert path.resolve().is_relative_to(Path.cwd())
assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
assert stat.S_IMODE(path.stat().st_mode) == 0o600
login = path.read_text(encoding="utf-8")
assert json.loads(login) == {auth}
_, _, payload = sys.stdin.read().partition("\\n")
assert json.loads(payload)["instructions"] == "Check coverage."
last_message = Path(args[args.index("--output-last-message") + 1])
print(json.dumps({{"type": "thread.started"}}))
if {failure} == "process":
    print("error: model gpt-x not supported", file=sys.stderr)
    sys.exit(1)
if {failure} == "approval":
    print(
        {approval_hint},
        json.loads(login)["tokens"]["access_token"],
        file=sys.stderr,
    )
    sys.exit(1)
if {failure} == "mixed":
    print("service unavailable", {approval_hint}, file=sys.stderr)
    sys.exit(1)
if {failure} == "protocol":
    print(json.dumps({{"type": "turn.failed", "error": {{"message": "Response failed"}}}}))
    sys.exit(0)
if {failure} == "signal":
    os.kill(os.getpid(), 15)
if {failure} == "credentials":
    print("credential diagnostic", *json.loads(login)["tokens"].values(), json.loads(login)["OPENAI_API_KEY"], file=sys.stderr)
    sys.exit(1)
if {failure} == "empty":
    sys.exit(1)
last_message.write_text(json.dumps({reply}, ensure_ascii=False), encoding="utf-8")
if {failure} == "encoding":
    last_message.write_bytes(b"\\xff" + login.encode("utf-8"))
print(json.dumps({{
    "type": "turn.completed",
    "usage": {{"input_tokens": 12, "cached_input_tokens": 3, "output_tokens": 4}},
}}))
"""


def test_subscription_only_codex_refuses_unit_api_key(monkeypatch):
    def unused_spawn(*args, **kwargs):
        pytest.fail("subscription-only unit API key reached the harness")

    monkeypatch.setattr("sew.judge_transport.spawn_and_capture", unused_spawn)
    judge = HarnessJudgeTransport(
        "codex", harness_auth="account", environment={}, subscription_only=True,
        codex_unit_auth=CodexUnitAuth(api_key="fixture-only"), work_unit=True,
    )
    with pytest.raises(JudgeTransportError, match="subscription_login_required"):
        judge({"instructions": "Fixture"})


def test_runner_stop_discards_raw_adapter_exception(tmp_path, capsys):
    def model(*args):
        try:
            raise JudgeTransportError("process_failed: fixture private detail")
        except JudgeTransportError as exc:
            raise RunnerStop("failed", "runner_failure") from exc

    def program(call):
        with pytest.raises(RunnerStop) as stop:
            call("fixture", {})
        assert stop.value.__cause__ is None
        assert stop.value.__context__ is None
        raise stop.value

    unit = {"budget": {"deadline_seconds": 1, "max_calls": 1, "max_tokens": 1}}
    assert execute_program(unit, 1, tmp_path, {}, [], model, program, "out.json",
                           started=0, clock=lambda: 0) == 1
    assert "reason=process_failed" in capsys.readouterr().err


def _run_codex_rubric(tmp_path, *, ascii_locale=False, failure=None):
    stub = tmp_path / "codex-stub"
    stub.write_text(
        f"#!{sys.executable}\n"
        + STUB.format(
            auth=AUTH,
            reply=REPLY,
            failure=repr(failure),
            approval_hint=repr(APPROVAL_HINT),
        ),
        encoding="utf-8",
    )
    stub.chmod(0o700)
    home = tmp_path / "home"
    home.mkdir()
    env = {
        "HOME": str(home),
        "PATH": os.pathsep.join([str(Path(sys.executable).parent), os.environ.get("PATH", os.defpath)]),
        "HQ_PYTHON3": sys.executable,
        "HTTPS_PROXY": "fixture-proxy",
        "SEW_CODEX_BIN": str(stub),
        "WORK_UNIT_HARNESS": "codex",
        "WORK_UNIT_CODEX_AUTH_JSON": json.dumps(AUTH),
    }
    ref = code_ref() or "0" * 40
    env["WORK_UNIT_RUNNER_CODE_REF"] = ref
    if ascii_locale:
        env.update(LC_ALL="C", PYTHONUTF8="0")
    bundle = tmp_path / "bundle"
    out = tmp_path / "out"
    inputs = {
        "harness": "codex",
        "arm_ids": [],
        "call_timeout": 10,
        "tasks": [
            {
                "key": "coverage",
                "payload": {
                    "instructions": "Check coverage.",
                    "response_contract": {"present": ["café"]},
                },
            }
        ],
        "repair_rules": {},
        "generation": 0,
    }
    content = json.dumps(inputs).encode()
    unit = {
        "contract": "work-unit/v1",
        "app": "searchlight",
        "job": "fixture",
        "role": "agreement",
        "stage": "rubric-coverage",
        "model": "fixture-model",
        "allow_model_change": False,
        "model_change_reason": None,
        "worker_classes": ["fixture"],
        "code_ref": ref,
        "command": "insight-unit",
        "budget": {"max_calls": 2, "max_tokens": 50, "deadline_seconds": 15},
        "bundle": {
            "files": [
                {"path": "rubric.json", "sha256": hashlib.sha256(content).hexdigest()}
            ]
        },
    }
    unit["unit_id"] = unit_id(unit)
    write_bundle(bundle, unit, {"rubric.json": content})

    completed = subprocess.run(
        [
            ROOT / "bin" / "hq-sew",
            "insight",
            "unit",
            "run",
            "--bundle",
            bundle,
            "--out",
            out,
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert (out / "result.json").is_file(), completed.stderr
    result = read_json(out / "result.json")
    validate("runner-result", result)
    return completed, result, out


@pytest.mark.parametrize("ascii_locale", [False, True])
def test_codex_rubric_unit_with_vended_login(tmp_path, ascii_locale):
    completed, result, out = _run_codex_rubric(tmp_path, ascii_locale=ascii_locale)

    assert completed.returncode == 0, (result, completed.stderr)
    assert completed.stderr == ""
    assert result["status"] == "succeeded"
    assert read_json(out / "rubric-replies.json") == {"coverage": {"reply": REPLY}}
    [usage] = result["usage"]
    assert (usage["tokens_in"], usage["tokens_cached"], usage["tokens_out"]) == (
        12,
        3,
        4,
    )


@pytest.mark.parametrize(
    ("failure", "reason", "diagnostic"),
    [
        (
            "encoding",
            "runner_failure",
            "UnicodeDecodeError at judge_transport:_call_once",
        ),
        (
            "process",
            "runner_failure",
            "JudgeTransportError at judge_transport:_fail reason=process_failed exit=1"
            " detail=error: model gpt-x not supported",
        ),
        (
            "approval",
            "approval_requested",
            "JudgeTransportError at judge_transport:_fail reason=approval_requested exit=1"
            f" detail={APPROVAL_HINT} <redacted:broker-token>",
        ),
        (
            "mixed",
            "provider_unavailable",
            None,
        ),
        (
            "protocol",
            "runner_failure",
            "JudgeTransportError at judge_transport:_fail reason=process_failed exit=0 detail=Response failed",
        ),
        (
            "signal",
            "runner_failure",
            "JudgeTransportError at judge_transport:_fail reason=process_failed exit=-15",
        ),
        (
            "empty",
            "runner_failure",
            "JudgeTransportError at judge_transport:_fail reason=process_failed exit=1",
        ),
        (
            "credentials",
            "runner_failure",
            "JudgeTransportError at judge_transport:_fail reason=process_failed exit=1"
            " detail=credential diagnostic" + " <redacted:broker-token>" * 4,
        ),
    ],
)
def test_codex_rubric_unit_failure_diagnostic(tmp_path, failure, reason, diagnostic):
    completed, result, _ = _run_codex_rubric(tmp_path, failure=failure)

    assert completed.returncode == 1
    assert result == {
        "attempt": 1,
        "status": "failed",
        "reason": reason,
        "outputs": [],
        "checkpoint": {},
        "usage": [],
    }
    assert completed.stderr == (f"sew-unit: adapter error {diagnostic}\n" if diagnostic else "")
    for secret in (*AUTH["tokens"].values(), AUTH["OPENAI_API_KEY"]):
        assert secret not in completed.stderr


@pytest.mark.parametrize(
    ("reason", "exit_code", "detail", "expected"),
    [
        ("process_failed", None, None, "reason=process_failed"),
        ("process_failed", "1", None, "reason=process_failed"),
        ("process_failed", True, None, "reason=process_failed"),
        (
            "process_failed",
            1,
            "fixture diagnostic",
            "reason=process_failed exit=1 detail=fixture diagnostic",
        ),
        (
            "process_failed",
            None,
            "fixture\n\x00diagnostic\u202e",
            "reason=process_failed detail=fixture diagnostic",
        ),
        ("process_failed", 1, 123, "reason=process_failed exit=1"),
        (
            "process_failed: raw suffix",
            1,
            "fixture diagnostic",
            "reason=process_failed exit=1",
        ),
        (
            "provider_unavailable",
            1,
            "fixture diagnostic",
            "reason=provider_unavailable",
        ),
        ("timed_out", 1, "fixture diagnostic", "reason=timed_out"),
        ("usage_limit", 1, "fixture diagnostic", "reason=usage_limit"),
        (
            "harness_auth_failed: Authorization: Bearer fixture-secret",
            None,
            "fixture diagnostic",
            "reason=harness_auth_failed",
        ),
        ("response_not_json\n", None, "fixture diagnostic", "reason=unrecognised"),
        ("a" * 65, None, "fixture diagnostic", "reason=unrecognised"),
    ],
)
def test_judge_transport_diagnostic(capsys, reason, exit_code, detail, expected):
    _report_adapter_error(
        JudgeTransportError(reason, exit_code=exit_code, detail=detail)
    )

    assert capsys.readouterr().err == (
        f"sew-unit: adapter error JudgeTransportError at runner:call {expected}\n"
    )
