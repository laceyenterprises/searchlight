"""Offline report, executable recipe, and publication tests using synthetic evidence."""

from datetime import timedelta
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from zipfile import ZipFile

import pytest
import yaml
from test_persona_grade import (
    COMMUNITY_A,
    DAY,
    JOB_A,
    PROFILE_A,
    PROFILE_B,
    PROFILE_C,
    BlueskyTransport,
    PersonaModel,
    make_cell,
    make_run,
    run_grade,
    study as study,
)

from sew import cli
from sew.persona import report
from sew.persona import artifacts, grade_scores, spacing
from sew.persona.policy import PersonaError
from sew.persona.recipe import load_recipe
from sew.persona.publish import publish
from sew.persona.report import render, summarize, validate_summary, write_report
from sew.persona.run import Cell, cell_path, read_json, recipe_executors, study_cells
from sew.persona.spend import StudyLedger
from sew.persona.truth import TruthValue
from sew.runner import atomic_write_json

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = ROOT / "tests/fixtures/persona/golden-report.md"
WITHDRAWN = "https://www.youtube.com/@example-withdrawn-new"


class ReportModel(PersonaModel):
    def ask(self, payload, meter):
        meter.grading_call = "fixture-grade"
        return super().ask(payload, meter)

    def __call__(self, payload):
        reply = super().__call__(payload)
        if "2,500 followers" in payload.get("page", "") and reply.get("verified"):
            reply["followers"] = 2500
        return reply


@pytest.fixture
def graded_run(tmp_path, study):
    run = tmp_path / "run"
    arms = ["exa.people", "exa.search", "recipe.default"]
    refs = [
        TruthValue(
            "creator-a",
            "youtube.followers",
            15_000,
            DAY.isoformat(),
            PROFILE_A,
            "first_party",
        ),
        TruthValue(
            "example-org",
            "greenhouse.jobs",
            [{"id": "42", "url": JOB_A, "title": "Teaching"}],
            DAY.isoformat(),
            JOB_A,
            "first_party",
        ),
    ]
    cells, ledger = make_run(run, study, arms, study.task_families, refs)
    prior = tmp_path / "prior.yaml"
    prior.write_text(
        """recipe: persona-default
from_study: example-prior-study
observation_date: '2026-12-06'
tasks:
  discovery: [exa.people, brave.search]
  metrics: [firecrawl.structured, exa.people]
  content: [firecrawl.structured]
  communities: [exa.search]
  org_signals: [parallel.task]
sources:
  metrics:
    firecrawl.structured:
      - recipe: persona-seed-v1
        from_study: null
        sha256: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
""",
        encoding="utf-8",
    )
    pin = load_recipe(prior, recipe_executors()).pin()
    manifest = read_json(run / "manifest.json")
    manifest.update(schema="sew-persona-run-v1", set_id=study.set_id, recipe=pin)
    atomic_write_json(run / "manifest.json", manifest)
    for arm in arms:
        for cell in cells.values():
            ledger.settle(ledger.reserve(arm, 1, run_cell=cell.id), 1)
        candidates = (
            (PROFILE_A, PROFILE_B, WITHDRAWN) if arm != "exa.search" else (PROFILE_C,)
        )
        make_cell(
            run,
            cells["discovery"],
            arm,
            [
                *(("followers", 15000, url) for url in candidates),
                ("creator_name", "Example Withdrawn New", WITHDRAWN),
            ],
        )
        make_cell(
            run,
            cells["metrics"],
            arm,
            [("followers", 15_000 if arm == "recipe.default" else 20_000, PROFILE_A)],
            traps=("repost", "identity_mismatch", "year_like_count")
            if arm == "exa.search"
            else (),
        )
        make_cell(
            run,
            cells["content"],
            arm,
            [("theme", "instrumentation", PROFILE_A), ("format", "video", PROFILE_A)],
        )
        make_cell(run, cells["communities"], arm, [("members", 1200, COMMUNITY_A)])
        make_cell(run, cells["org_signals"], arm, [("role_title", "teaching", JOB_A)])
    discovery_path = cell_path(run, cells["discovery"], "exa.people")
    atomic_write_json(
        discovery_path, {**read_json(discovery_path), "response": "synthetic raw body"}
    )
    pages = {
        PROFILE_A: "public profile 150,000 followers",
        PROFILE_B: "public profile 2,500 followers",
        WITHDRAWN: "public profile 15,000 followers",
        PROFILE_C: "page gone",
        COMMUNITY_A: "1,200 members",
    }
    model = ReportModel([])
    run_grade(
        run,
        study,
        read_page=pages.__getitem__,
        transport=BlueskyTransport(),
        extractor=model,
        judge=model,
    )
    optout = tmp_path / "optout.txt"
    optout.write_text("name=Example Withdrawn New\n", encoding="utf-8")
    return run, pin, optout


def test_spacing_bundle_shows_recall_and_honors_late_optout(
    graded_run, study, monkeypatch
):
    run, _, optout = graded_run
    cell = next(cell for cell in study_cells(study) if cell.task == "metrics")
    prefix = "https://example.com/voice-a/"

    def link(url):
        if url.startswith(prefix):
            return "youtube", None, url
        return None

    for module in (artifacts, grade_scores, spacing):
        monkeypatch.setattr(module, "post_link", link)
    for arm, ages in (
        ("exa.people", (60, 50, 40, 30, 20, 10, 2)),
        ("exa.search", (60, 50, 30, 10, 2)),
    ):
        make_cell(
            run,
            cell,
            arm,
            [
                ("followers", 15_000, PROFILE_A),
                *(
                    (
                        "post",
                        True,
                        f"{prefix}{age}",
                        (DAY - timedelta(days=age)).isoformat(),
                    )
                    for age in ages
                ),
            ],
        )
    run_grade(run, study)
    summary = summarize(run)
    assert summary["spacing"]["measurements"]
    assert any(
        row["recall"]["value"] == 5 / 7 for row in summary["spacing"]["measurements"]
    )
    assert len(summary["spacing"]["posts"]) == 6
    assert {row["voice_id"] for row in summary["spacing"]["measurements"]} == {
        "spacing-voice-01"
    }
    rendered = render(summary)
    assert "## Spacing" in rendered
    assert "71% (arm union) · incomplete sample" in rendered
    assert prefix in report.bundle_files(summary)["spacing.csv"]
    optout.write_text(f"name={cell.creator.name}\n")
    summary = summarize(run, optout_path=optout)
    assert not summary["spacing"]["measurements"]
    assert prefix not in report.bundle_files(summary)["spacing.csv"]


def test_replace_bundle_clears_retired_spacing(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    (old / "spacing.csv").write_text("stale evidence")
    (new / "summary.json").write_text("{}")
    report.replace_bundle_files(new, old)
    assert sorted(path.name for path in old.iterdir()) == ["summary.json"]


def test_golden_report_renders_byte_identically(graded_run, capsys):
    run, _, optout = graded_run
    assert (
        cli.main(["persona", "report", "--run-dir", str(run), "--optout", str(optout)])
        == 0
    )
    output = run / "report"
    assert capsys.readouterr().out.strip() == str(output)
    summary = read_json(output / "summary.json")
    assert (
        (output / "REPORT.md").read_bytes()
        == GOLDEN.read_bytes()
        == render(summary).encode()
    )
    assert summary["discovered_voices"] == [
        {"voice": "@example-voice (youtube)", "followers": 150000},
        {"voice": "voice-01", "followers": 2500},
    ]
    dashboard = (output / "dashboard.html").read_text()
    assert dashboard.count('class="persona-card"') == 5
    assert "width=device-width" in dashboard and 'class="persona-range"' in dashboard
    assert "Name-alike or mismatched account (1)" in dashboard
    assert "Leave-one-out consensus coverage" in dashboard
    assert "synthetic raw body" not in dashboard


def test_recipe_carries_hybrid_win_and_deduplicates_discovery_union(graded_run):
    run, pin, optout = graded_run
    summary = summarize(run, optout_path=optout)
    assert summary["tasks"]["metrics"]["ranked"][0] == ["recipe.default"]
    assert summary["tasks"]["discovery"]["ranked"][0] == [
        "exa.people",
        "recipe.default",
    ]
    output = write_report(run, optout_path=optout)
    recipe = load_recipe(output / "recipe.yaml", recipe_executors())
    assert recipe.tasks["discovery"] == ("exa.people", "brave.search")
    assert recipe.tasks["metrics"] == ("firecrawl.structured", "exa.people")
    assert recipe.tasks["org_signals"] == ("parallel.task", "exa.search")
    assert (
        recipe.from_study == summary["study"]
        and recipe.observation_date == DAY.isoformat()
    )
    identity = {key: pin[key] for key in ("recipe", "from_study", "sha256")}
    assert recipe.sources["discovery"]["exa.people"] == [identity]
    assert recipe.sources["metrics"]["firecrawl.structured"] == [
        identity,
        *pin["sources"]["metrics"]["firecrawl.structured"],
    ]


@pytest.mark.parametrize(
    ("step", "reason"), [("recipe.default", "cyclic"), ("native.example", "unresolved")]
)
def test_invalid_pinned_recipe_refused_before_publication(
    graded_run, tmp_path, step, reason
):
    run, pin, _ = graded_run
    pin["tasks"]["discovery"] = [step]
    recipe_path = tmp_path / "invalid.yaml"
    recipe_path.write_text(
        yaml.safe_dump({key: value for key, value in pin.items() if key != "sha256"})
    )
    with pytest.raises(PersonaError, match=reason):
        load_recipe(recipe_path, recipe_executors())
    for path in (run / "manifest.json", run / "grading/grading.json"):
        atomic_write_json(path, {**read_json(path), "recipe": pin})
    dest = tmp_path / "reports" / "2026-12-07-example-study"
    with pytest.raises(PersonaError, match=reason):
        from sew.persona.publish import publish

        publish(run, dest)
    assert not dest.exists()


def test_scripts_discover_published_fixture_by_summary_schema(
    graded_run, tmp_path, monkeypatch
):
    run, _, optout = graded_run
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    for part in ("catalogs", "config", "design", "docs", "lib", "reports", "scripts", "site"):
        shutil.copytree(ROOT / part, checkout / part)
    for document in ("README.md", "WORKBENCH.md", "RUNBOOK-gap.md"):
        shutil.copy(ROOT / document, checkout)
    name = "2026-12-07-example-study"
    dest = checkout / "reports" / name
    monkeypatch.chdir(checkout / "reports")
    args = ["persona", "publish", "--run-dir", str(run), "--to", name]
    assert cli.main(args) == 0
    assert "@example-withdrawn-new" in (dest / "REPORT.md").read_text()
    assert cli.main([*args, "--replace", "--optout", str(optout)]) == 0
    assert {path.name for path in dest.iterdir()} == {
        "summary.json",
        "REPORT.md",
        "dashboard.html",
        "recipe.yaml",
        "methodology.md",
        "reproduce.md",
    }
    for path in dest.iterdir():
        text = path.read_text()
        assert not any(
            value in text.casefold()
            for value in (
                "example-speaker.example",
                "example-withdrawn-new",
                "example withdrawn new",
                "synthetic raw body",
            )
        )
    assert (checkout / "reports/README.md").read_text().count(
        f"]({name}/REPORT.md)"
    ) == 1
    with ZipFile(checkout / "scripts/site_assets/study-pages.zip") as pages:
        for page in ("index.html", "results.html", "studies.html"):
            assert f'href="study-{name}.html"' in pages.read(page).decode("utf-8"), page
    page = (checkout / "site" / f"study-{name}.html").read_text()
    assert 'class="persona-card"' in page
    assert ".persona-card" in page.split("<style>", 1)[1].split("</style>", 1)[0]
    assert read_json(dest / "summary.json")["recipe"]["from_study"] == name
    # The subprocess timeouts only guard against hangs.
    for args in [["check_reports.py"], ["build_site.py", "--check"]]:
        subprocess.run(
            [sys.executable, "scripts/" + args[0], *args[1:]],
            cwd=checkout,
            check=True,
            timeout=180,
        )
    monkeypatch.setenv("SEW_REPORT_PRIVATE_NAMES", "example-withdrawn-new")
    dashboard = dest / "dashboard.html"
    dashboard.write_text(dashboard.read_text() + "\n<!-- example-withdrawn-new -->\n")
    recipe_path = dest / "recipe.yaml"
    recipe_path.write_text(recipe_path.read_text() + "\n# example-withdrawn-new\n")
    check = subprocess.run(
        [sys.executable, "scripts/check_reports.py"],
        cwd=checkout,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert (
        check.returncode != 0
        and f"reports/{name}/dashboard.html: internal identifier" in check.stderr
    )
    assert f"reports/{name}/recipe.yaml: internal identifier" in check.stderr
    assert "example-withdrawn-new" not in check.stderr


def test_historical_recipe_validation_uses_published_executor_snapshot(
    graded_run, monkeypatch
):
    run, _, optout = graded_run
    output = write_report(run, optout_path=optout)
    summary = read_json(output / "summary.json")
    monkeypatch.setattr(report, "recipe_executors", lambda: {})
    executors = validate_summary(summary)

    assert "brave.search" in executors
    assert load_recipe(output / "recipe.yaml", executors).tasks["discovery"] == (
        "exa.people",
        "brave.search",
    )
    with pytest.raises(PersonaError, match="unresolved"):
        load_recipe(output / "recipe.yaml", {})


def test_blank_names_do_not_share_an_opt_out(graded_run):
    run, _, optout = graded_run
    discovery = next(
        cell
        for cell in read_json(run / "manifest.json")["cells"]
        if cell["task"] == "discovery"
    )
    path = cell_path(run, Cell("discovery", discovery["subject"], ()), "exa.people")
    evidence = read_json(path)
    assert "records" in evidence
    for profile_url in (PROFILE_A, WITHDRAWN):
        evidence["records"].append(
            {
                "field": "creator_name",
                "value": " ",
                "source_url": profile_url,
            }
        )
    atomic_write_json(path, evidence)

    summary = summarize(run, optout_path=optout)
    assert {"voice": "@example-voice (youtube)", "followers": 150000} in summary[
        "discovered_voices"
    ]


def test_publication_rejects_invalid_existing_destinations(graded_run, tmp_path):
    run, _, _ = graded_run
    dest = tmp_path / "2026-12-07-example-study"
    dest.symlink_to(tmp_path / "missing")
    with pytest.raises(PersonaError, match="already exists"):
        publish(run, dest, replace=True)
    assert dest.is_symlink()

    dest.unlink()
    publish(run, dest)
    for previous in ([], {**read_json(dest / "summary.json"), "set": []}):
        atomic_write_json(dest / "summary.json", previous)
        with pytest.raises(PersonaError, match="same persona study bundle"):
            publish(run, dest, replace=True)


def test_interrupted_report_staging_keeps_existing_bundle(graded_run, monkeypatch):
    run, _, optout = graded_run
    output = write_report(run, optout_path=optout)
    original = {path.name: path.read_bytes() for path in output.iterdir()}

    def interrupted_staging(directory, summary):
        directory.mkdir()
        (directory / "summary.json").write_text("{}")
        raise OSError("simulated write failure")

    monkeypatch.setattr(report, "write_bundle", interrupted_staging)
    with pytest.raises(OSError, match="simulated write failure"):
        write_report(run, optout_path=optout)
    assert {path.name: path.read_bytes() for path in output.iterdir()} == original


def _write_steps(run, cell, arm, steps):
    path = cell_path(run, cell, arm)
    atomic_write_json(path, {**read_json(path), "steps": steps})


def test_step_failures_count_by_arm_and_reason_and_old_cells_still_report(
    graded_run, study
):
    run, _, optout = graded_run
    cells = {cell.task: cell for cell in study_cells(study)}
    _write_steps(
        run,
        cells["discovery"],
        "exa.search",
        [{"arm": "exa.search", "status": "failed", "reason": "post_step_http_429"}],
    )
    _write_steps(
        run,
        cells["communities"],
        "exa.search",
        [{"arm": "exa.search", "status": "failed", "reason": "post_step_http_429"}],
    )
    _write_steps(
        run,
        cells["content"],
        "exa.people",
        [
            {"arm": "exa.people", "status": "ok"},
            {"arm": "exa.people", "status": "ok", "reason": "no_usable_evidence"},
            # A cell saved before reasons were kept has no reason at all.
            {"arm": "exa.people", "status": "unavailable"},
        ],
    )
    # Anything outside the fixed vocabulary is counted, never copied.
    _write_steps(
        run,
        cells["org_signals"],
        "exa.search",
        [{"arm": "exa.search", "status": "failed", "reason": "raw vendor text"}],
    )
    summary = summarize(run, optout_path=optout)
    assert summary["step_failures"] == [
        {"arm": "exa.people", "reason": "no_usable_evidence", "count": 1},
        {"arm": "exa.people", "reason": "not_recorded", "count": 1},
        {"arm": "exa.search", "reason": "post_step_http_429", "count": 2},
        {"arm": "exa.search", "reason": "unrecognized", "count": 1},
    ]
    validate_summary(summary)
    text = render(summary)
    assert "## Step failures" in text
    assert "| `exa.search` | `post_step_http_429` | 2 |" in text
    assert "raw vendor text" not in text
    assert "| `exa.people` | `no_usable_evidence` | 1 |" in text


def test_a_run_without_failed_steps_renders_no_failure_section(graded_run):
    run, _, optout = graded_run
    summary = summarize(run, optout_path=optout)
    assert summary["step_failures"] == []
    assert "Step failures" not in render(summary)


def test_report_names_the_judge_and_states_the_subscription_basis(graded_run):
    run, _, optout = graded_run
    api = summarize(run, optout_path=optout)
    assert api["grading"]["basis"] == "api"
    assert "paid API calls charged to the study ledger" in render(api)
    path = run / "grading/grading.json"
    grading = read_json(path)
    roles = {
        "judge": {
            "harness": "claude-code",
            "model": "judge-fixture-1",
            "calls": 14,
            "attempts": 16,
            "usd": 0.0,
        },
        "extractor": {
            "harness": "codex",
            "model": "extract-fixture-2",
            "calls": 1,
            "usd": 0.0,
        },
    }
    atomic_write_json(
        path,
        {
            **grading,
            "judge": {"harness": "claude-code", "model": "judge-fixture-1"},
            "grading_extractor": {"harness": "codex", "model": "extract-fixture-2"},
            "grading": {"basis": "subscription", "roles": roles},
        },
    )
    summary = summarize(run, optout_path=optout)
    validate_summary(summary)
    assert summary["judge"] == "judge-fixture-1"
    assert summary["grading"] == {"basis": "subscription", "roles": roles}
    output = write_report(run, optout_path=optout)
    for name in ("REPORT.md", "methodology.md"):
        text = (output / name).read_text()
        assert "Grading basis: subscription calls with no dollar charge." in text
        assert "The judge ran `judge-fixture-1` on the `claude-code` subscription" in text
        assert "16 recorded attempts, 14 accepted answers" in text
        assert "(1 accepted answer)" in text
        assert "Dollar totals include only API calls." in text
    assert "judge `judge-fixture-1`" in (output / "methodology.md").read_text()


@pytest.mark.parametrize(
    ("subscription_role", "auth", "provider"),
    [
        ("judge", "account", None),
        ("judge", "broker", "claude-code-corp"),
        ("extractor", None, None),
        ("both", None, None),
    ],
)
def test_reproduce_preserves_roles_from_a_published_bundle(
    graded_run, tmp_path, agent_os_host, subscription_role, auth, provider
):
    run, _, optout = graded_run
    path = run / "grading/grading.json"
    grading = read_json(path)
    roles = grading["grading"]["roles"]
    roles["judge"]["model"] = "judge-fixture-1"
    grading["judge"] = "judge-fixture-1"
    if subscription_role in {"judge", "both"}:
        roles["judge"].update(harness="claude-code", usd=0.0)
        grading["judge"] = {"harness": "claude-code", "model": "judge-fixture-1"}
    if subscription_role in {"extractor", "both"}:
        roles["extractor"].update(harness="codex", model="extract-fixture-2", usd=0.0)
        grading["grading_extractor"] = {
            "harness": "codex",
            "model": "extract-fixture-2",
        }
    grading["grading"]["basis"] = (
        "subscription" if subscription_role == "both" else "mixed"
    )
    if auth:
        grading["grading"]["harness_auth"] = auth
    if provider:
        grading["grading"]["claude_broker_provider"] = provider
    atomic_write_json(path, grading)
    output = tmp_path / f"{DAY.isoformat()}-mixed-fixture"
    publish(run, output, optout_path=optout)
    text = (output / "reproduce.md").read_text()
    (command,) = (
        part for part in text.split("`") if part.startswith("sew persona grade")
    )
    args = cli.build_parser().parse_args(
        shlex.split(command)[1:] + ["--set", "synthetic-study", "--max-usd", "150"]
    )
    assert args.seed == grading["seed"]
    assert args.judge_model == roles["judge"]["model"]
    assert args.judge_harness == roles["judge"].get("harness")
    assert args.extractor_harness == roles["extractor"].get("harness")
    assert args.extractor_model == (
        "extract-fixture-2" if args.extractor_harness else None
    )
    assert args.harness_auth == auth
    assert args.claude_broker_provider == provider
    assert cli._claude_provider_auth(
        args, [args.judge_harness or args.extractor_harness]
    ) == (auth or "broker")
    assert (
        f"`sew persona run --dry-run --extractor-model {grading['extractor']}`" in text
    )


def test_a_summary_saved_before_grading_basis_existed_stays_valid(graded_run):
    run, _, optout = graded_run
    summary = summarize(run, optout_path=optout)
    del summary["grading"], summary["step_failures"], summary["spend_by_arm"]
    validate_summary(summary)
    assert "Spend by arm" not in render(summary)
    assert "Unreconciled spend" not in report._methodology(summary)
    assert "Grading basis" not in render(summary)
    assert "Grading basis" not in report._methodology(summary)
    reproduce = report._reproduce(summary)
    assert f"`sew persona grade --seed {summary['seed']}`" in reproduce


def test_unreconciled_spend_is_reported_per_arm_next_to_spent(graded_run, study):
    run, _, optout = graded_run
    cells = {cell.task: cell for cell in study_cells(study)}
    cell = cells["communities"]
    path = cell_path(run, cell, "exa.search")
    ledger = StudyLedger(run, max_usd=150)
    ledger.settle(ledger.reserve("exa.search", "0.20", run_cell=cell.id), "0.20")
    ledger.reserve("exa.search", "0.05", run_cell=cell.id)
    # A legacy interrupted attempt has no durable cell link. Accounting keeps it
    # in the run total even though the completed cell cannot claim that cost.
    ledger.reserve("exa.search", "0.10")
    atomic_write_json(
        path,
        {
            **read_json(path),
            "cost": {"usd": 1.25, "credits": 0.0, "unreconciled_usd": 0.05},
        },
    )
    summary = summarize(run, optout_path=optout, publishing=True)
    validate_summary(summary)
    rows = {row["arm"]: row for row in summary["spend_by_arm"]}
    assert rows["exa.search"] == {
        "arm": "exa.search",
        "spent_usd": 5.35,
        "unreconciled_usd": 0.15,
        "outside_cells_usd": 0.10,
    }
    assert rows["exa.people"]["unreconciled_usd"] == 0
    text = render(summary)
    assert "| `exa.search` | $5.350 | $0.150 | $0.100 |" in text
    assert "| `exa.people` | $5.000 | $0.000 | $0.000 |" in text
    assert "at their reserved amount" in text
    assert "Run spend outside saved cells is excluded." in report._methodology(summary)


def test_report_and_publish_read_a_pre_dispatch_ledger(graded_run, tmp_path):
    run, _, optout = graded_run
    path = run / "spend.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE grading_dispatch")
        db.execute("DROP TABLE run_cell_attempts")
        db.execute(
            "INSERT INTO attempts (operation, reserved_units) VALUES ('exa.search', 125000000)"
        )
    before = path.read_bytes()
    offline = write_report(run, optout_path=optout)
    public = publish(run, tmp_path / f"{DAY}-historical-persona", optout_path=optout)
    for bundle in (offline, public):
        rows = read_json(bundle / "summary.json")["spend_by_arm"]
        exa = next(row for row in rows if row["arm"] == "exa.search")
        assert exa["spent_usd"] >= 5.125
        assert exa["unreconciled_usd"] == 0.125
        assert (
            "older grading attempts without those links"
            in (bundle / "REPORT.md").read_text()
        )
    assert path.read_bytes() == before


def test_persona_schema_enforces_spacing_bounds():
    from sew.insight.report import validate

    schema = {
        "properties": {"share": {"maximum": 1}, "ci95": {"minItems": 2, "maxItems": 2}}
    }
    assert validate({"share": 1, "ci95": [0, 1]}, schema) == []
    assert validate({"share": 1.1, "ci95": [0]}, schema) == [
        "$.share: above maximum",
        "$.ci95: too few items",
    ]
    assert validate({"ci95": [0, 1, 2]}, schema) == ["$.ci95: too many items"]


def test_spacing_ids_are_consecutive_after_panel_filter():
    from sew.persona.policy import OptOuts

    rows = [
        {
            "subject": subject,
            "arm": "fixture.metrics",
            "details": {
                "spacing_accounts": [],
                "spacing_name": subject,
                "spacing_counts": {"x.spacing_posts": 5},
                "post_recall": {},
            },
        }
        for subject in ("first", "middle", "third")
    ]
    summary = report._spacing_summary({"cells": rows}, DAY, OptOuts(), {"first", "third"})
    assert [row["voice_id"] for row in summary["measurements"]] == [
        "spacing-voice-01",
        "spacing-voice-02",
    ]
