"""Exercise CI shell boundaries without downloads, sudo or firewall changes."""

import importlib.util
import json
import os
import runpy
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("ci_scope", ROOT / "scripts/ci_scope.py")
ci_scope = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ci_scope)


def executable(path, body):
    path.write_text("#!/bin/bash\nset -euo pipefail\n" + body)
    path.chmod(0o755)


def run_macos_clone_proof(
    tmp_path, github_actions, selected, firewall_status, *, rule_load_status=0
):
    commands = tmp_path / "commands"
    commands.mkdir()
    # Exercise the real offline runner and its guard, stubbing privileged commands.
    executable(
        commands / "git",
        f"""if [[ "$*" == *clone* ]]; then
  mkdir -p "${{@: -1}}/scripts"
  cp {shlex.quote(str(ROOT / "scripts/test-offline.sh"))} "${{@: -1}}/scripts/"
fi
if [[ "$*" == *rev-parse* ]]; then echo deadbeef; fi
""",
    )
    tools = tmp_path / "venv-tools"
    tools.mkdir()
    executable(
        commands / "python3",
        f"""if [[ "$*" == "-m pip cache dir" ]]; then
  echo /tmp/synthetic-pip-cache
  exit
fi
mkdir -p "${{@: -1}}/bin"
cp {shlex.quote(str(tools))}/* "${{@: -1}}/bin/"
""",
    )
    executable(tools / "uname", "echo Darwin\n")
    executable(
        tools / "sudo",
        f"""case "$1" in
  /sbin/pfctl)
    shift
    case "$*" in
      "-s info") {firewall_status} ;;
      "-f /etc/pf.conf") echo "firewall restored" ;;
      "-f "*)
        grep -Fx 'set skip on lo0' "$2"
        grep -Fx 'block return out proto {{ tcp udp }} all user root' "$2"
        exit {rule_load_status}
        ;;
      "-e") echo "firewall enabled" ;;
      "-d") echo "firewall disabled" ;;
      *) exit 25 ;;
    esac
    ;;
  --preserve-env=*) shift; exec "$@" ;;
  *) printf 'sudo: %s: command not found\\n' "$1" >&2; exit 1 ;;
esac
""",
    )
    executable(tools / "sew", "echo 'mode         standalone'\n")
    executable(
        tools / "python3",
        """[[ "${SYNTHETIC_PARENT_SECRET+x}" == "" ]]
[[ "$SEW_MODE" == standalone ]]
[[ "$SEW_TEST_INSTALLED" == 1 ]]
[[ "$PIP_CACHE_DIR" == /tmp/synthetic-pip-cache ]]
if [[ "$*" == *pytest* ]]; then
  [[ "$SEW_OFFLINE_TESTS" == 1 && "$SEW_REQUIRE_SEATBELT" == 1 ]]
  [[ "$PYTEST_DISABLE_PLUGIN_AUTOLOAD" == 1 ]]
  [[ "$*" == *"-p xdist.plugin -n auto --dist worksteal --durations=30"* ]]
  if [[ "$*" == *tests/test_example.py* ]]; then echo 'selected file reached'; fi
  echo 'offline pytest reached'
fi
""",
    )
    # A minimal parent makes unset/false cases independent of the test host.
    environment = {
        "PATH": f"{commands}:/usr/bin:/bin",
        "SEW_PUBLICATION_BATTERY": "0",
        "SYNTHETIC_PARENT_SECRET": "synthetic-parent-value",
    }
    if github_actions is not None:
        environment["GITHUB_ACTIONS"] = github_actions
    return subprocess.run(
        ["bash", str(ROOT / "scripts/public-clone-proof.sh"), *selected],
        check=False,
        env=environment,
        capture_output=True,
        text=True,
        timeout=15,
    )


@pytest.mark.parametrize("github_actions", ["true", "false", None])
@pytest.mark.parametrize("selected", [[], ["tests/test_example.py"]])
def test_clone_proof_reaches_macos_offline_suite_only_on_actions(
    tmp_path, github_actions, selected
):
    result = run_macos_clone_proof(
        tmp_path, github_actions, selected, 'echo "Status: Disabled"'
    )
    if github_actions == "true":
        assert result.returncode == 0, result.stdout + result.stderr
        assert ("selected file reached" in result.stdout) == bool(selected)
        assert "offline pytest reached" in result.stdout
        assert result.stdout.index("firewall enabled") < result.stdout.index(
            "offline pytest reached"
        )
        assert result.stdout.index("offline pytest reached") < result.stdout.index(
            "firewall restored"
        )
        assert "firewall disabled" in result.stdout
        assert "public-clone proof passed" in result.stdout
    else:
        assert result.returncode == 1, result.stdout + result.stderr
        assert (
            "Offline runner failed (runner check): "
            "macOS offline runner requires a disposable hosted runner\n"
        ) in result.stderr
        assert "offline pytest reached" not in result.stdout


def test_macos_clone_proof_reports_firewall_status_failure(tmp_path):
    result = run_macos_clone_proof(
        tmp_path, "true", [], "echo 'pfctl: status probe refused' >&2; exit 23"
    )
    assert result.returncode == 23
    assert "pfctl: status probe refused" in result.stderr
    assert "Offline runner failed (exit 23): sudo /sbin/pfctl -s info" in result.stderr
    assert (
        'Standalone clone proof failed (exit 23): scripts/test-offline.sh "$@"'
        in result.stderr
    )
    assert "offline pytest reached" not in result.stdout


def test_macos_clone_proof_restores_firewall_when_loading_rules_fails(tmp_path):
    result = run_macos_clone_proof(
        tmp_path, "true", [], 'echo "Status: Enabled"', rule_load_status=24
    )
    assert result.returncode == 24
    assert "Offline runner failed (exit 24): sudo /sbin/pfctl -f " in result.stderr
    assert "firewall restored" in result.stdout
    assert "firewall disabled" not in result.stdout
    assert "offline pytest reached" not in result.stdout


@pytest.mark.parametrize(
    "output,exit_code,annotations",
    [
        ("suite passed\n", 0, []),
        (
            "FAILED tests/test_example.py::test_example - assertion\n",
            1,
            ["FAILED tests/test_example.py::test_example - assertion"],
        ),
        (
            "  \x1b[31mFAILED tests/test_example.py::test_example - 50%\x1b[0m\n",
            1,
            ["FAILED tests/test_example.py::test_example - 50%25"],
        ),
        (
            "E   AssertionError: example\nERROR tests/test_example.py\n",
            1,
            ["E   AssertionError: example", "ERROR tests/test_example.py"],
        ),
        (
            (
                "    E = example\n    E is not None\n    E   = example\n"
                "\x1b[31mE   AssertionError: example\x1b[0m\n"
            ),
            1,
            ["E   AssertionError: example"],
        ),
        (
            "".join(f"E   AssertionError: {index}\n" for index in range(20))
            + "FAILED tests/test_example.py::test_example\nERROR tests/test_setup.py\n",
            1,
            [f"E   AssertionError: {index}" for index in range(12, 20)]
            + [
                "FAILED tests/test_example.py::test_example",
                "ERROR tests/test_setup.py",
            ],
        ),
        (
            "Successfully installed searchlight\n[notice] update pip\n"
            "pfctl: status probe refused\n"
            "Offline runner failed (exit 23): sudo /sbin/pfctl -s info\n"
            'Standalone clone proof failed (exit 23): scripts/test-offline.sh "$@"\n',
            23,
            [
                "Offline runner failed (exit 23): sudo /sbin/pfctl -s info",
                'Standalone clone proof failed (exit 23): scripts/test-offline.sh "$@"',
            ],
        ),
        (
            "Successfully installed searchlight\n[notice] update pip\n",
            1,
            ["Standalone clone proof exited with status 1. See the step log."],
        ),
        ("", 1, ["Standalone clone proof exited with status 1. See the step log."]),
    ],
)
def test_suite_step_reports_failures(tmp_path, output, exit_code, annotations):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    executable(
        scripts / "public-clone-proof.sh",
        f"printf '%s' {shlex.quote(output)}\nexit {exit_code}\n",
    )
    # Match the workflow's python3 to this test interpreter on either platform.
    commands = tmp_path / "commands"
    commands.mkdir()
    (commands / "python3").symlink_to(sys.executable)
    workflow = yaml.safe_load((ROOT / ".github/workflows/standalone.yml").read_text())
    step = next(
        step
        for step in workflow["jobs"]["standalone"]["steps"]
        if step.get("name") == "Fresh installed clone suite without external network"
    )
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", step["run"]],
        check=False,
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{commands}:/usr/bin:/bin",
            "RUNNER_TEMP": str(tmp_path),
            "CI_EVENT": "pull_request",
            "TEST_FILES": "[]",
        },
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == exit_code, result.stderr
    assert output in result.stdout
    assert [
        line.removeprefix("::error::")
        for line in result.stdout.splitlines()
        if line.startswith("::error::")
    ] == annotations


def test_main_uses_existing_smoke_without_entering_clone_suite(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "smoke.py").write_text("print('existing synthetic smoke reached')\n")
    executable(scripts / "public-clone-proof.sh", "exit 99\n")
    commands = tmp_path / "commands"
    commands.mkdir()
    (commands / "python3").symlink_to(sys.executable)
    workflow = yaml.safe_load((ROOT / ".github/workflows/standalone.yml").read_text())
    step = next(
        step
        for step in workflow["jobs"]["standalone"]["steps"]
        if step.get("name") == "Fresh installed clone suite without external network"
    )
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", step["run"]],
        cwd=tmp_path,
        env={**os.environ, "PATH": f"{commands}:/usr/bin:/bin", "CI_EVENT": "push"},
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    assert result.stdout.strip() == "existing synthetic smoke reached"


@pytest.mark.parametrize(
    "paths,expected",
    [
        ([], False),
        (["docs/guide.md", "reports/example/summary.json"], True),
        (
            [
                "lib/python/sew/kernel/changes/PNBFIX-10.md",
                "tests/fixtures/work-unit/v1/README.md",
            ],
            True,
        ),
        (["tests/fixtures/work-unit/v1/vectors.json"], False),
        (["reports/example/REPORT.md", "reports/example/card.png"], True),
        (["reports/2026-09-26-search-api-head-to-head/code/sets/S1.json"], False),
        (
            ["reports/2026-09-26-search-api-head-to-head/code/stage_c/sets/SV.json"],
            False,
        ),
        (
            [
                "reports/2026-09-26-search-api-head-to-head/data/stage-b/runs/SM/runs_m01.json"
            ],
            False,
        ),
        (["reports/2026-10-03-search-gap-bench/reproduce.md"], False),
        (["reports/2026-09-29-web-search-bakeoff/suite.yaml"], False),
        (["docs/architecture/STATE-MACHINES.md"], False),
        (["docs/guide.md", "reports/2026-09-29-web-search-bakeoff/suite.yaml"], False),
        (["docs/changes/SLCI-02.md", "lib/python/sew/cli.py"], False),
        (["docs/example.py"], True),
        (["reports/example/test.py"], False),
        (["reports/example/script.sh"], False),
        (["reports/example/index.html"], True),
        (["docs/fixture.json"], True),
        ([".github/workflows/standalone.yml"], False),
        (["pyproject.toml"], False),
        (["tests/test_ci_runners.py"], False),
        (["scripts/ci_scope.py"], False),
        (["catalogs/gap/tasks.json"], False),
        (["config/provider-arm-tools.yaml"], False),
        (["site/index.html"], True),
    ],
)
def test_documentation_scope_is_an_allowlist(paths, expected):
    assert ci_scope.documentation_only(paths) is expected


def test_scope_diff_keeps_deletions_and_renames(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)
    for key, value in (("user.name", "Test"), ("user.email", "test@example.org")):
        subprocess.run(["git", "config", key, value], check=True)
    (tmp_path / "code.py").write_text("pass\n")
    subprocess.run(["git", "add", "code.py"], check=True)
    subprocess.run(["git", "commit", "-qm", "base"], check=True)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    (tmp_path / "docs").mkdir()
    subprocess.run(["git", "mv", "code.py", "docs/guide.md"], check=True)
    subprocess.run(["git", "commit", "-qm", "rename"], check=True)
    assert ci_scope.scope("pull_request", base, "HEAD", tmp_path)["mode"] == "full"
    assert (
        ci_scope.scope("pull_request", "missing-ref", "HEAD", tmp_path)["mode"]
        == "full"
    )
    assert ci_scope.scope("pull_request", base, base, tmp_path)["mode"] == "full"
    assert ci_scope.full_suite("schedule", "", "")
    assert ci_scope.full_suite("workflow_dispatch", "", "")
    assert not ci_scope.full_suite("push", "", "")


@pytest.mark.parametrize(
    "event,oses,versions",
    [
        ("pull_request", ["ubuntu-latest"], ["3.12"]),
        ("push", ["ubuntu-latest"], ["3.12"]),
        ("schedule", ["ubuntu-latest", "macos-latest"], ["3.11", "3.12", "3.13"]),
        (
            "workflow_dispatch",
            ["ubuntu-latest", "macos-latest"],
            ["3.11", "3.12", "3.13"],
        ),
    ],
)
def test_workflow_event_matrices(event, oses, versions):
    from types import SimpleNamespace

    workflow = yaml.safe_load((ROOT / ".github/workflows/standalone.yml").read_text())
    matrix = workflow["jobs"]["standalone"]["strategy"]["matrix"]
    for axis, expected in (("os", oses), ("python", versions)):
        expression = matrix[axis].removeprefix("${{").removesuffix("}}").strip()
        expression = expression.replace("&&", "and").replace("||", "or")
        assert (
            eval(
                expression,
                {"__builtins__": {}, "fromJSON": json.loads},
                {"github": SimpleNamespace(event_name=event)},
            )
            == expected
        )


@pytest.mark.parametrize(
    "path, included, excluded",
    [
        (
            "scripts/searchlight_site/pages.py",
            "tests/test_build_site.py",
            "tests/test_gap_code_corpus.py",
        ),
        (
            "lib/python/sew/insight/dashboard.py",
            "tests/test_dashboard_leaderboard.py",
            "tests/test_repository.py",
        ),
        (
            "tests/test_build_site.py",
            "tests/test_build_site.py",
            "tests/test_gap_code_corpus.py",
        ),
    ],
)
def test_affected_test_selection(path, included, excluded):
    result = ci_scope.select([path])
    assert result["mode"] == "selected", result
    assert included in result["tests"]
    assert excluded not in result["tests"]


def test_pr_78_wording_change_skips_clone_proof():
    paths = [
        "reports/2026-11-11-software-factory-insight-bakeoff/summary.json",
        "reports/2026-11-11-software-factory-insight-bakeoff/REPORT.md",
        "reports/2026-11-11-software-factory-insight-bakeoff/dashboard.html",
        "site/study-2026-11-11-software-factory-insight-bakeoff.html",
    ]
    result = ci_scope.select(paths)
    assert result["mode"] == "content-only"
    assert not result["tests"] and not result["battery"]


@pytest.mark.parametrize(
    "path",
    [
        "pyproject.toml",
        "tests/conftest.py",
        "tests/containment.py",
        ".github/workflows/standalone.yml",
        "unknown-input",
    ],
)
def test_unmapped_and_shared_inputs_run_full(path):
    assert ci_scope.select([path])["mode"] == "full"


def test_parse_error_runs_full(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/bad.py").write_text("invalid python!\n")
    assert ci_scope.select(["scripts/bad.py"], tmp_path)["mode"] == "full"


def test_path_loads_transitive_imports_and_data(tmp_path):
    for directory in ("scripts", "tests", "lib/python/sew"):
        (tmp_path / directory).mkdir(parents=True)
    (tmp_path / "scripts/load.py").write_text("import sew.child\n")
    (tmp_path / "lib/python/sew/child.py").write_text(
        "INPUT = ROOT / 'tasks' / 'example.json'\n"
    )
    (tmp_path / "tests/test_load.py").write_text(
        "spec_from_file_location('load', ROOT / 'scripts' / 'load.py')\n"
    )
    (tmp_path / "tests/test_other.py").write_text("pass\n")
    for path in ("scripts/load.py", "lib/python/sew/child.py", "tasks/example.json"):
        result = ci_scope.select([path], tmp_path)
        assert result["mode"] == "selected", result
        assert list(result["tests"]) == ["tests/test_load.py"]
    assert ci_scope.select(["fixtures/unknown.json"], tmp_path)["mode"] == "full"


@pytest.mark.parametrize("fixture", ["sample.json", "sample.py"])
@pytest.mark.parametrize("test_dir", ["tests", "tests/sub"])
def test_test_relative_fixture_selects_reader(tmp_path, fixture, test_dir):
    tests = tmp_path / test_dir
    assets = tests / "fixtures" / "examples"
    assets.mkdir(parents=True)
    (assets / fixture).write_text("pass\n")
    (tests / "test_reader.py").write_text(
        "ASSETS = Path(__file__).parent / 'fixtures' / 'examples'\n"
    )
    (tests / "test_other.py").write_text("pass\n")
    result = ci_scope.select([f"{test_dir}/fixtures/examples/{fixture}"], tmp_path)
    assert result["mode"] == "selected", result
    assert list(result["tests"]) == [f"{test_dir}/test_reader.py"]
    assert not result["battery"]
    filename = "unmapped.py"
    unknown = tests / "fixtures" / filename
    unknown.write_text("pass\n")
    result = ci_scope.select([unknown.relative_to(tmp_path).as_posix()], tmp_path)
    assert result["mode"] == "full", result


@pytest.mark.parametrize(
    "reference",
    [
        "'fixtures/'",
        "f'fixtures/{name}'",
        "'tests/fixtures/'",
    ],
)
def test_fixture_prefix_does_not_claim_unmapped_file(tmp_path, reference):
    fixtures = tmp_path / "tests/fixtures/group"
    fixtures.mkdir(parents=True)
    (fixtures / "unmapped.py").write_text("pass\n")
    (tmp_path / "tests/test_reader.py").write_text(f"INPUT = {reference}\n")
    result = ci_scope.select(["tests/fixtures/group/unmapped.py"], tmp_path)
    assert result["mode"] == "full", result


@pytest.mark.parametrize(
    "reference",
    [
        "f'fixtures/group/{name}-pip.txt'",
        "Path(__file__).parent / 'fixtures' / 'group' / name / 'sample.py'",
        "Path(__file__).parent / f'fixtures/group/{name}'",
    ],
)
def test_dynamic_fixture_path_selects_reader(tmp_path, reference):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_reader.py").write_text(f"INPUT = {reference}\n")
    owned = "tests/fixtures/group/sample.py"
    result = ci_scope.select([owned], tmp_path)
    assert result["mode"] == "selected", result
    assert result["tests"] == {"tests/test_reader.py": [owned]}
    assert ci_scope.select(["tests/fixtures/sibling/sample.py"], tmp_path)["mode"] == "full"


@pytest.mark.parametrize("backend", ["seatbelt", "bubblewrap"])
def test_sandbox_fixture_selects_reader(backend):
    path = f"tests/fixtures/sandbox/{backend}-pip.txt"
    result = ci_scope.select([path])
    assert result["mode"] == "selected", result
    assert result["tests"]["tests/test_gap_sandbox.py"] == [path]


def test_chained_fixture_path_does_not_claim_sibling_directory(tmp_path):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_reader.py").write_text(
        "INPUT = Path(__file__).parent / 'fixtures' / 'group' / 'v1' / 'a.json'\n"
    )
    owned = "tests/fixtures/group/v1/a.json"
    result = ci_scope.select([owned], tmp_path)
    assert result["mode"] == "selected", result
    assert result["tests"] == {"tests/test_reader.py": [owned]}
    result = ci_scope.select(["tests/fixtures/group/v2/b.json"], tmp_path)
    assert result["mode"] == "full", result


def test_declared_state_documentation_selects_contract_tests():
    path = "docs/architecture/searchlight-states.md"
    result = ci_scope.select([path])
    assert result["mode"] == "selected", result
    assert result["tests"]["tests/test_smv_contracts.py"] == [path]


def _git(root, *args):
    return subprocess.check_output(["git", *args], cwd=root, text=True).strip()


def _stale_pr_repo(tmp_path, pr_path, merge=True):
    """Main advances after the PR branches; return (stale_base, head, pr_head)."""
    _git(tmp_path, "init", "-q", "-b", "main")
    for key, value in (("user.name", "Test"), ("user.email", "test@example.org")):
        _git(tmp_path, "config", key, value)
    for directory in ("lib/python/sew", "tests", "scripts", "docs"):
        (tmp_path / directory).mkdir(parents=True)
    files = {
        "lib/python/sew/alpha.py": "A = 1\n",
        "lib/python/sew/beta.py": "B = 1\n",
        "tests/test_alpha.py": "import sew.alpha\n",
        "tests/test_beta.py": "import sew.beta\n",
    }
    for path, text in files.items():
        (tmp_path / path).write_text(text)
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "base")
    stale_base = _git(tmp_path, "rev-parse", "HEAD")
    _git(tmp_path, "checkout", "-qb", "pr")
    (tmp_path / pr_path).write_text("A = 2\n" if pr_path.endswith(".py") else "note\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "pr")
    pr_head = _git(tmp_path, "rev-parse", "HEAD")
    _git(tmp_path, "checkout", "-q", "main")
    (tmp_path / "lib/python/sew/beta.py").write_text("B = 2\n")
    _git(tmp_path, "commit", "-qam", "main moves on")
    if merge:
        _git(tmp_path, "merge", "-q", "--no-ff", "-m", "merge", pr_head)
        return stale_base, _git(tmp_path, "rev-parse", "HEAD"), pr_head
    _git(tmp_path, "checkout", "-q", "pr")
    return stale_base, pr_head, pr_head


@pytest.mark.parametrize("merge", [True, False])
def test_pr_scope_ignores_main_commits_made_after_the_pr_base(tmp_path, merge):
    base, head, pr_head = _stale_pr_repo(tmp_path, "docs/note.md", merge)
    result = ci_scope.scope("pull_request", base, head, tmp_path, pr_head=pr_head)
    assert result["mode"] == "content-only", result


@pytest.mark.parametrize("merge", [True, False])
def test_pr_scope_selects_only_the_prs_own_module_tests(tmp_path, merge):
    base, head, pr_head = _stale_pr_repo(tmp_path, "lib/python/sew/alpha.py", merge)
    result = ci_scope.scope("pull_request", base, head, tmp_path, pr_head=pr_head)
    assert result["mode"] == "selected", result
    assert list(result["tests"]) == ["tests/test_alpha.py"]


def test_pr_scope_same_merge_commit_preserves_empty_diff(tmp_path):
    _, merge_head, pr_head = _stale_pr_repo(tmp_path, "lib/python/sew/alpha.py")
    assert (
        ci_scope.scope("pull_request", merge_head, merge_head, tmp_path, pr_head)[
            "mode"
        ]
        == "full"
    )


def test_pr_scope_checks_the_second_parent_against_the_pr_head(tmp_path):
    base, head, pr_head = _stale_pr_repo(tmp_path, "docs/note.md")
    exact = ci_scope.scope("pull_request", base, head, tmp_path, pr_head=pr_head)
    assert exact["mode"] == "content-only", exact
    _git(tmp_path, "branch", "pr-head", pr_head)
    for ref in (pr_head[:8], "pr-head"):
        assert (
            ci_scope.scope("pull_request", base, head, tmp_path, pr_head=ref) == exact
        )
    # A merge commit that is not the checkout merge falls back to the merge-base,
    # which here is the stale base, so main's own change shows up.
    other = ci_scope.scope("pull_request", base, head, tmp_path, pr_head=base)
    assert other["mode"] == "selected", other


def test_pr_scope_without_pr_head_includes_changes_before_a_topic_merge(tmp_path):
    base, _, _ = _stale_pr_repo(tmp_path, "lib/python/sew/alpha.py", merge=False)
    _git(tmp_path, "checkout", "-qb", "topic", base)
    (tmp_path / "docs/note.md").write_text("note\n")
    _git(tmp_path, "add", "docs/note.md")
    _git(tmp_path, "commit", "-qm", "topic docs")
    _git(tmp_path, "checkout", "-q", "pr")
    _git(tmp_path, "merge", "-q", "--no-ff", "-m", "merge topic", "topic")

    result = ci_scope.scope("pull_request", base, "HEAD", tmp_path)
    assert result["mode"] == "selected", result
    assert list(result["tests"]) == ["tests/test_alpha.py"]


def test_pr_scope_with_unreadable_ref_runs_full(tmp_path):
    base, head, _ = _stale_pr_repo(tmp_path, "docs/note.md")
    assert ci_scope.scope("pull_request", base, "missing", tmp_path)["mode"] == "full"
    assert ci_scope.scope("pull_request", "missing", head, tmp_path)["mode"] == "full"


@pytest.mark.parametrize("directory", ["tests", "scripts"])
@pytest.mark.parametrize("qualified", [False, True])
def test_helper_import_names_select_the_importer(tmp_path, directory, qualified):
    (tmp_path / directory).mkdir()
    (tmp_path / "tests").mkdir(exist_ok=True)
    helper = f"{directory}/probe_helper.py"
    (tmp_path / helper).write_text("X = 1\n")
    module = f"{directory}.probe_helper" if qualified else "probe_helper"
    (tmp_path / "tests/test_probe_q.py").write_text(f"from {module} import X\n")
    result = ci_scope.select([helper], tmp_path)
    assert result["mode"] == "selected", result
    assert list(result["tests"]) == ["tests/test_probe_q.py"]


@pytest.mark.parametrize("suffix", [".py", ".sh", ".js", ".ts"])
def test_report_executable_runs_full(tmp_path, suffix):
    path = f"reports/probe/build{suffix}"
    (tmp_path / path).parent.mkdir(parents=True)
    (tmp_path / path).write_text("# synthetic build script\n")
    result = ci_scope.select([path], tmp_path)
    assert result["mode"] == "full", result
    assert result["reason"] == f"unmapped path: {path}"


def test_colliding_module_names_run_full_only_for_colliding_changes(tmp_path):
    for directory in ("scripts", "tests", "lib/python/sew"):
        (tmp_path / directory).mkdir(parents=True)
    for directory in ("scripts", "tests"):
        (tmp_path / f"{directory}/probe_dup.py").write_text("X = 1\n")
        (tmp_path / f"tests/test_{directory}.py").write_text(
            f"from {directory}.probe_dup import X\n"
        )
    (tmp_path / "tests/test_bare.py").write_text("from probe_dup import X\n")
    (tmp_path / "lib/python/sew/probe.py").write_text("pass\n")
    # An unrelated change must build the map without the former StopIteration.
    result = ci_scope.select(["lib/python/sew/probe.py"], tmp_path)
    assert result["mode"] == "selected", result
    closures, _ = ci_scope.dependency_map(tmp_path)
    for directory in ("scripts", "tests"):
        path = f"{directory}/probe_dup.py"
        assert path in closures[f"tests/test_{directory}.py"]
        assert path not in closures["tests/test_bare.py"]
        result = ci_scope.select([path], tmp_path)
        assert result["mode"] == "full", result
        assert result["reason"] == "ambiguous module name: probe_dup"


@pytest.mark.parametrize(
    "directories",
    [("scripts",), ("scripts", "tests", "design", "design/glyphs")],
)
def test_root_initializers_keep_package_names(tmp_path, directories):
    (tmp_path / "tests").mkdir()
    for directory in directories:
        package = directory.replace("/", ".")
        helper = directory.replace("/", "_") + "_probe"
        (tmp_path / directory).mkdir(parents=True, exist_ok=True)
        (tmp_path / directory / "__init__.py").write_text(f"from .{helper} import X\n")
        (tmp_path / directory / f"{helper}.py").write_text("X = 1\n")
        test = f"tests/test_import_{package.replace('.', '_')}.py"
        (tmp_path / test).write_text(f"import {package}\n")
    bare_test = "tests/test_bare_initializer.py"
    (tmp_path / bare_test).write_text("import __init__\n")

    ambiguous = {}
    closures, _ = ci_scope.dependency_map(tmp_path, ambiguous)
    assert not ambiguous
    assert closures[bare_test] == {bare_test}
    for directory in directories:
        package = directory.replace("/", ".")
        test = f"tests/test_import_{package.replace('.', '_')}.py"
        initializer = f"{directory}/__init__.py"
        assert initializer in closures[test]
        helper = directory.replace("/", "_") + "_probe"
        assert f"{directory}/{helper}.py" in closures[test]
        result = ci_scope.select([initializer], tmp_path)
        assert result["mode"] == "selected", result
        expected = {
            f"tests/test_import_{other.replace('/', '_')}.py"
            for other in directories
            if other == directory or other.startswith(f"{directory}/")
        }
        assert set(result["tests"]) == expected


def test_pr_74_selects_build_site_without_gap_corpus():
    paths = [
        "design/glyphs/glyphs.html",
        "design/glyphs/index.json",
        "design/glyphs/searchlight_glyphs.py",
        "design/vocabulary.md",
        "scripts/build_site.py",
        "scripts/searchlight_site/components.py",
        "scripts/searchlight_site/data.py",
        "scripts/searchlight_site/pages.py",
        "site/index.html",
        "site/infographic.svg",
        "site/learn.html",
        "site/report-2026-09-26-search-api-head-to-head.html",
        "site/report-2026-10-05-agent-search-behavior.html",
        "site/results.html",
        "tests/test_build_site.py",
    ]
    result = ci_scope.select(paths)
    assert result["mode"] == "selected", result
    assert "tests/test_build_site.py" in result["tests"]
    assert "tests/test_gap_code_corpus.py" not in result["tests"]
    assert (
        "design/glyphs/searchlight_glyphs.py"
        in result["tests"]["tests/test_build_site.py"]
    )


def test_unreached_mapped_python_selects_nothing(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/orphan.py").write_text("pass\n")
    result = ci_scope.select(["scripts/orphan.py"], tmp_path)
    assert result["mode"] == "selected", result
    assert not result["tests"]
    assert "no test reaches scripts/orphan.py" in result["reason"]
    assert ci_scope.select(["scripts/deleted.py"], tmp_path)["mode"] == "full"


def test_empty_selection_skips_suite_and_logs_to_summary(tmp_path, monkeypatch, capsys):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/orphan.py").write_text("pass\n")
    selector = tmp_path / "scripts/ci_scope.py"
    selector.write_bytes((ROOT / "scripts/ci_scope.py").read_bytes())
    summary, output = tmp_path / "summary", tmp_path / "output"
    for key, value in {
        "CI_EVENT": "pull_request",
        "CI_BASE": "base",
        "CI_HEAD": "head",
        "GITHUB_STEP_SUMMARY": str(summary),
        "GITHUB_OUTPUT": str(output),
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(
        subprocess, "check_output", lambda *args, **kwargs: b"scripts/orphan.py\0"
    )
    runpy.run_path(str(selector), run_name="__main__")
    assert "run_suite=false\n" in output.read_text()
    assert "no test reaches scripts/orphan.py" in summary.read_text()
    assert "no test reaches scripts/orphan.py" in capsys.readouterr().out


def test_broad_selection_stays_selected(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "scripts/shared.py").write_text("pass\n")
    for number in range(5):
        (tmp_path / f"tests/test_{number}.py").write_text(
            "import shared\n" if number < 4 else "pass\n"
        )
    result = ci_scope.select(["scripts/shared.py"], tmp_path)
    assert result["mode"] == "selected", result
    assert len(result["tests"]) == 4


def test_gap_verify_selects_its_broad_dependency_closure():
    closures, _ = ci_scope.dependency_map(ROOT)
    assert "lib/python/sew/gap/verify.py" in closures["tests/test_gap_verify.py"]
    assert "lib/python/sew/gap/verify.py" in closures["tests/test_gap_code_corpus.py"]
    result = ci_scope.select(["lib/python/sew/gap/verify.py"])
    assert result["mode"] == "selected"
    assert (
        len(result["tests"])
        > len([p for p in closures if p.startswith("tests/test_")]) * 0.6
    )
    assert "tests/test_gap_code_corpus.py" in result["tests"]


def test_fixture_battery_tracks_inputs():
    assert not ci_scope.select(["scripts/searchlight_site/pages.py"])["battery"]
    assert ci_scope.select(["fixtures/example.json"])["battery"]
    assert ci_scope.select(["scripts/offline-fixture-battery.py"])["battery"]


def test_site_assets_select_their_readers():
    result = ci_scope.select(["scripts/site_assets/site.css"])
    assert result["mode"] == "selected"
    assert "tests/test_build_site.py" in result["tests"]
    assert "tests/test_gap_code_corpus.py" not in result["tests"]


def test_full_scope_does_not_run_unaffected_fixture_battery():
    assert not ci_scope.select([".github/workflows/standalone.yml"])["battery"]


@pytest.mark.parametrize("suffix", ["unmapped.py", "x/unmapped.json"])
def test_real_selector_falls_back_for_unmapped_fixture(suffix):
    assert ci_scope.select([f"tests/fixtures/{suffix}"])["mode"] == "full"


@pytest.mark.parametrize(
    "path",
    [
        "reports/2026-10-03-search-gap-bench/reproduce.md",
        "reports/2026-09-29-web-search-bakeoff/suite.yaml",
    ],
)
def test_real_selector_reaches_report_readers(path):
    result = ci_scope.select([path])
    assert result["mode"] == "selected"
    assert {
        "tests/test_published_reports.py",
        "tests/test_persona_report.py",
        "tests/test_build_site.py",
    } <= result["tests"].keys()
