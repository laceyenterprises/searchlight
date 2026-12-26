from copy import deepcopy
from dataclasses import replace
from datetime import date
from decimal import Decimal
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest
from conftest import FakeModel, Transport

from sew import broker_auth, cli, judge_transport
from sew.catalog import module_root
from sew.judge_transport import JudgeTransportError
from sew.persona import billing, capture, public_page, research, run as bench
from sew.persona.arms import evidence
from sew.persona.arms.search import Evidence, SearchResult
from sew.persona.arms.structured import AlexandriaTool, ArmError, ArmResult
from sew.persona.catalog import load_study_set
from sew.persona.importer import import_arm
from sew.persona.policy import PersonaError, PublicAccount
from sew.persona.recipe import Recipe
from sew.persona.spend import StudyLedger
from sew.providers import CredentialResolver, CredentialUnavailable, HttpResponse

FIXTURES = Path(__file__).parent / "fixtures" / "persona"
DAY = date(2026, 12, 7)
MODEL = next(iter(billing.MODEL_RATES))
EXA_KEY = "synthetic-credential-evidence-fixture"
CONTACT = "unsolicited-example@example.test"
PROFILE = "https://x.com/example_voice"


class BenchTransport(Transport):
    def request(self, method, url, *, headers, json_body, timeout_seconds):
        self.calls.append((method, url, dict(headers), json_body))
        if url.endswith("/agent/runs"):
            return HttpResponse(
                200,
                {"id": "fixture", "status": "completed", "costDollars": {"total": 0.5}},
            )
        if url.endswith("/search"):
            assert headers["x-api-key"] == EXA_KEY
            return HttpResponse(
                200,
                {
                    "costDollars": {"total": 0.008},
                    "debug": EXA_KEY,
                    "contact": CONTACT,
                    "results": [
                        {
                            "url": PROFILE,
                            "highlights": [
                                "Example account has 12345 followers.",
                                f"Contact {CONTACT}.",
                            ],
                            "summary": {
                                "profiles": [
                                    {
                                        "handle": "example_voice",
                                        "public_professional": True,
                                        "followers": 12345,
                                        "contact": CONTACT,
                                    }
                                ]
                            },
                        }
                    ],
                },
            )
        if url.endswith("/contents"):
            return HttpResponse(
                200,
                {
                    "costDollars": {"total": 0.001},
                    "results": [
                        {"url": PROFILE, "text": "Example Voice has 12345 followers."}
                    ],
                },
            )
        pytest.fail(f"unexpected offline request to {url}")


class BenchModel(FakeModel):
    model_id = MODEL

    def ask(self, payload, meter):
        meter.reserve("model", "0.002")
        meter.record_charge(billing.Cost(Decimal("0.001"), None, "measured"))
        self.seen.append(payload)
        return self.reply(payload)

    def reply(self, payload):
        if payload["instructions"] == evidence.EXTRACT:
            return {
                "claims": [
                    {
                        "field": "creator_name",
                        "value": "Example Voice",
                        "source": 1,
                        "as_of": str(DAY),
                    },
                    {
                        "field": "followers",
                        "value": 12345,
                        "source": 1,
                        "as_of": str(DAY),
                    }
                ]
            }
        return {"supported": {str(claim["index"]): True for claim in payload["claims"]}}


@pytest.fixture
def inputs(tmp_path, monkeypatch):
    study = load_study_set(FIXTURES / "synthetic-study.yaml")
    monkeypatch.setattr(bench, "today", lambda: DAY)
    monkeypatch.setattr(billing, "today", lambda: DAY)
    seed = module_root() / bench.SEED
    resolver = CredentialResolver(
        environ={
            "SEW_EXA_API_KEY": EXA_KEY,
            "SEW_YOUTUBE_API_KEY": "fake-youtube-test-key",
        }
    )
    directory = tmp_path / "study"
    return study, directory, seed, resolver


def plan_for(inputs, **kw):
    study, directory, seed, resolver = inputs
    return bench.plan_run(
        study,
        directory,
        recipe_path=seed,
        resolver=resolver,
        **{"extractor_model": MODEL, "max_usd": "20", **kw},
    )


def test_cli_dry_run_prints_full_study_without_resolving_credentials(
    inputs, monkeypatch, capsys
):
    study, directory, seed, _ = inputs
    monkeypatch.setattr("sew.persona.catalog.load_set", lambda _: study)
    monkeypatch.setenv("SEW_YOUTUBE_API_KEY_REF", "env:TEST_LOCAL_CREDENTIAL")
    monkeypatch.setenv("TEST_LOCAL_CREDENTIAL", "fake-youtube-test-key")
    monkeypatch.setattr(
        CredentialResolver, "resolve", lambda *_: pytest.fail("dry run resolved a key")
    )
    args = [
        "persona",
        "run",
        "--set",
        study.set_id,
        "--run-dir",
        str(directory),
        "--max-usd",
        "20",
        "--extractor-model",
        MODEL,
        "--recipe",
        str(seed),
        "--dry-run",
    ]
    assert cli.main(args) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["tasks"] == {task: 1 for task in study.task_families}
    assert output["cells"] == 50
    assert output["estimated_source_eligibility"] == {
        "planned_metric_fields": 10,
        "first_party_percent": 20,
        "public_page_percent": 0,
    }
    assert output["measured_leave_one_out_consensus_coverage"] == "pending grading"
    assert "perplexity.sonar" not in output["unverified_profile_fields"]
    assert "perplexity.sonar" not in output["approval"]["arms"]
    assert set(output["estimated_spend_by_stage_usd"]) == {
        "truth_capture",
        "arm_run",
        "grading",
    }
    assert output["approval"]["recipe"]["tasks"]["metrics"] == ["firecrawl.structured"]
    assert not directory.exists()


def test_live_rejects_full_study_estimate_and_changed_pin_before_io(inputs, tmp_path):
    _, directory, seed, resolver = inputs
    transport = BenchTransport()
    model = BenchModel([])
    short = plan_for(inputs, max_usd="1")
    with pytest.raises(PersonaError, match="full-study estimate"):
        bench.run(
            short,
            approved=short.pin,
            transport=transport,
            resolver=resolver,
            model=model,
        )
    plan = plan_for(inputs)
    with pytest.raises(PersonaError, match="approved dry-run"):
        bench.run(plan, transport=transport, resolver=resolver, model=model)
    for change in ({"sha256": "bad"}, {"tasks": {"discovery": ["exa.search"]}}):
        mismatched = deepcopy(plan.pin)
        mismatched["recipe"].update(change)
        with pytest.raises(PersonaError, match="approved dry-run"):
            bench.run(
                plan,
                approved=mismatched,
                transport=transport,
                resolver=resolver,
                model=model,
            )
    other = tmp_path / "seed.yaml"
    other.write_text(seed.read_text() + "# revised recipe\n")
    with pytest.raises(PersonaError, match="recipe changed"):
        bench.run(
            replace(plan, recipe_path=other),
            approved=plan.pin,
            transport=transport,
            resolver=resolver,
            model=model,
        )
    other.write_text(seed.read_text().replace("exa.people", "exa.missing"))
    with pytest.raises(PersonaError, match="unresolved task step"):
        bench.run(
            replace(plan, recipe_path=other),
            approved=plan.pin,
            transport=transport,
            resolver=resolver,
            model=model,
        )
    assert not transport.calls and not model.seen and not directory.exists()


def test_run_preserves_professional_evidence_and_charge_without_contact_or_key(
    inputs, caplog
):
    _, directory, _, resolver = inputs
    plan = plan_for(inputs)
    transport = BenchTransport()
    model = BenchModel([])
    bench.run(
        plan, approved=plan.pin, transport=transport, resolver=resolver, model=model
    )
    cell = json.loads(
        (directory / "cells/discovery-example-persona/recipe.default.json").read_text()
    )
    assert cell["request"]["steps"] == plan.pin["recipe"]["tasks"]["discovery"]
    assert cell["records"][-1]["value"] == 12345
    assert cell["records"][-1]["source_arms"] == ["exa.people"]
    search_cell = bench.read_json(
        directory / "cells/discovery-example-persona/exa.search.json"
    )
    assert any(
        row["field"] == "creator_name" and row["value"] == "Example Voice"
        for row in search_cell["records"]
    )
    assert cell["cost"]["usd"] == 0.008
    manifests = json.loads((directory / "manifest.json").read_text())
    assert manifests == plan.pin
    for artifact in directory.rglob("*"):
        if artifact.is_file():
            data = artifact.read_bytes()
            assert all(item.encode() not in data for item in (CONTACT, EXA_KEY))
    assert all(item not in caplog.text for item in (CONTACT, EXA_KEY))
    calls = len(transport.calls)
    outcome = bench.run(
        plan_for(inputs), transport=transport, resolver=resolver, model=model
    )
    assert outcome["cells_by_status"] == {"resumed": 50}
    assert len(transport.calls) == calls


def test_shared_outstanding_reservations_survive_restart_and_block_paid_calls(inputs):
    _, directory, _, resolver = inputs
    plan = plan_for(inputs)
    original = StudyLedger(directory, max_usd=plan.cap)
    truth_attempt = original.reserve("truth:x", "19.99")
    assert truth_attempt is not None
    reopened = StudyLedger(directory, max_usd=plan.cap)
    assert reopened.total() == Decimal("19.99")
    assert reopened.reserve("grading:judge", "0.02") is None
    transport = BenchTransport()
    with pytest.raises(PersonaError, match="existing study spend cap"):
        wrong_cap = plan_for(inputs, max_usd="21")
        bench.run(
            wrong_cap,
            approved=wrong_cap.pin,
            transport=transport,
            resolver=resolver,
            model=BenchModel([]),
        )
    summary = bench.run(
        plan,
        approved=plan.pin,
        transport=transport,
        resolver=resolver,
        model=BenchModel([]),
    )
    assert summary["cells_by_status"]["blocked"]
    assert not transport.calls
    assert reopened.total() == Decimal("19.99")
    reopened.settle(truth_attempt, "19.98")
    assert reopened.total() == Decimal("19.98")


def test_import_validates_entire_jsonl_then_projects_it(inputs, tmp_path):
    study, directory, _, resolver = inputs
    plan = plan_for(inputs)
    bench.run(
        plan,
        approved=plan.pin,
        transport=BenchTransport(),
        resolver=resolver,
        model=BenchModel([]),
    )
    data = {
        "task": "discovery",
        "persona_or_subject": "example-persona",
        "field": "followers",
        "value": 12345,
        "as_of": str(DAY),
        "source_url": PROFILE,
        "via": EXA_KEY,
        "email": CONTACT,
    }
    path = tmp_path / "input.jsonl"
    path.write_text(json.dumps(data) + "\n" + json.dumps({**data, "value": -1}) + "\n")
    with pytest.raises(PersonaError, match="line 2"):
        import_arm(
            study, directory, arm_name="fixture", records_path=path, resolver=resolver
        )
    artifact = directory / "cells/discovery-example-persona/native.fixture.json"
    assert not artifact.exists()
    path.write_text(
        "\n".join(
            json.dumps(row)
            for row in [
                data,
                {**data, "field": "email", "value": CONTACT},
                {**data, "source_url": f"{PROFILE}?email={CONTACT}"},
            ]
        )
    )
    assert (
        import_arm(
            study, directory, arm_name="fixture", records_path=path, resolver=resolver
        )["records"]
        == 1
    )
    result = json.loads(artifact.read_text())
    assert [row["via"] for row in result["records"]] == ["native.fixture"]
    assert json.loads((directory / "imports.json").read_text()) == {
        "native.fixture": ["discovery-example-persona"]
    }
    assert CONTACT not in artifact.read_text() and EXA_KEY not in artifact.read_text()


def test_import_projects_labels_accounts_and_multi_persona_evidence(inputs, tmp_path):
    study, directory, seed, resolver = inputs
    persona = study.personas[0]
    creator = replace(
        study.panel[0], accounts=(PublicAccount("twitter", "@example_voice"),)
    )
    study = replace(
        study,
        personas=(
            persona,
            replace(
                persona,
                id="security-persona",
                themes=("security",),
                skills=("auditing",),
            ),
            replace(persona, id="other-persona", skills=("tuning",), target_orgs=()),
        ),
        panel=(creator,),
    )
    plan = plan_for((study, directory, seed, resolver))
    credentials = bench.credentials_for(resolver, plan.profiles)
    cells = {cell.task: cell for cell in plan.cells if cell.creator or cell.org}
    content_query = bench._task_request(plan, cells["content"], credentials).query
    assert "instrumentation, security" in content_query
    org_query = bench._task_request(plan, cells["org_signals"], credentials).query
    assert "teaching, auditing" in org_query and "tuning" not in org_query

    job = "https://boards.greenhouse.io/example-org/jobs/123"
    community = "https://www.reddit.com/r/python"
    rows = [
        ("discovery", persona.id, "creator_name", "Example Voice", PROFILE),
        ("communities", persona.id, "conversation", "API limits", community),
        (
            "metrics",
            creator.id,
            "followers",
            12345,
            "https://twitter.com/example_voice",
        ),
        ("content", creator.id, "theme", "security", f"{PROFILE}/status/1"),
        ("content", creator.id, "format", "text", "https://x.com/i/status/2"),
        ("org_signals", "example-org", "role_title", "auditing", job),
        ("org_signals", "example-org", "recurring_ask", "auditing", job),
    ]
    rejected = [
        ("discovery", persona.id, "creator_name", CONTACT, PROFILE),
        ("discovery", persona.id, "creator_name", "Example Withdrawn Voice", PROFILE),
        ("communities", persona.id, "conversation", EXA_KEY, community),
        ("communities", persona.id, "conversation", "Home address", community),
        ("communities", persona.id, "conversation", "www.example.test", community),
        ("content", creator.id, "theme", "security", "https://x.com/other/status/1"),
        (
            "content",
            creator.id,
            "format",
            "text",
            "https://www.linkedin.com/feed/update/urn:li:activity:3",
        ),
        ("org_signals", "example-org", "role_title", "tuning", job),
    ]
    directory.mkdir()
    (directory / "manifest.json").write_text(json.dumps(plan.pin))
    path = tmp_path / "input.jsonl"
    path.write_text(
        "\n".join(
            json.dumps(
                {
                    "task": task,
                    "persona_or_subject": subject,
                    "field": field,
                    "value": value,
                    "source_url": url,
                    "as_of": str(DAY),
                    "via": "fixture",
                }
            )
            for task, subject, field, value, url in rows + rejected
        )
    )
    result = import_arm(
        study, directory, arm_name="fixture", records_path=path, resolver=resolver
    )
    assert result["records"] == len(rows)
    actual = {
        (row["task"], row["persona_or_subject"], row["field"], row["value"])
        for artifact in directory.glob("cells/*/native.fixture.json")
        for row in json.loads(artifact.read_text())["records"]
    }
    assert actual == {row[:4] for row in rows}


def test_firecrawl_distinguishes_missing_contracts_from_unsupported_accounts(inputs):
    plan = plan_for(inputs)
    cell = next(cell for cell in plan.cells if cell.task == "content")
    arm = bench.FIRECRAWL_STRUCTURED
    meter = billing.Meter(
        StudyLedger(plan.directory, max_usd=plan.cap), arm, plan.arm_cap, DAY
    )

    def execute(cell):
        return bench._execute_step(
            plan,
            cell,
            arm,
            meter,
            None,
            None,
            None,
            None,
            None,
            None,
            writer_block_reason=None,
        )

    assert execute(cell) == ("not_applicable", [], [])
    creator = replace(
        cell.creator, accounts=(PublicAccount("twitter", "example_voice"),)
    )
    assert execute(replace(cell, creator=creator)) == ("blocked", [], [])


@pytest.mark.parametrize(
    ("error", "status", "reason"),
    [
        (ArmError, "failed", "arm_error"),
        (billing.CallBlocked, "blocked", "call_blocked"),
    ],
)
def test_structured_step_keeps_earlier_account_records(
    inputs, monkeypatch, error, status, reason
):
    _, directory, _, resolver = inputs
    plan = plan_for(inputs)
    credentials = bench.credentials_for(resolver, plan.profiles)
    cell = next(cell for cell in plan.cells if cell.task == "metrics")
    query = bench._task_request(plan, cell, credentials)
    arm = bench.EXA_PEOPLE
    meter = billing.Meter(
        StudyLedger(directory, max_usd=plan.cap), arm, plan.arm_cap, DAY
    )
    first, _ = cell.creator.accounts
    record = evidence.PersonaRecord(
        "metrics",
        cell.subject,
        "followers",
        12345,
        str(DAY),
        bench.account_url(*bench._identity(first)),
        arm,
    )

    def execute_account(_runner, _arm, target):
        if target.account != first:
            raise error("fixture exception")
        return ArmResult(records=[record])

    monkeypatch.setattr(bench.StructuredArms, "execute", execute_account)

    def execute(step):
        return bench._execute_step(
            plan,
            cell,
            step,
            meter,
            None,
            None,
            credentials,
            query,
            None,
            None,
            writer_block_reason=None,
        )

    result = bench._cell_result(plan, cell, arm, execute, meter, credentials)
    assert result["status"] == "ok"
    expected = {"arm": arm, "status": status, "reason": reason}
    if status == "failed":
        expected |= {"error_class": "ArmError", "stage": "search"}
    assert result["steps"] == [expected]
    assert [row["value"] for row in result["records"]] == [12345]


def test_writer_cap_block_reaches_parallel_cell_status(inputs):
    _, directory, _, resolver = inputs
    plan = plan_for(inputs, arm_max_usd="0.000001")
    arm = "parallel.search"
    plan.pin["arms"] = [arm]
    credentials = bench.credentials_for(resolver, plan.profiles)
    credentials.credentials[plan.profiles[arm].credential] = ("fixture", "test")
    cell = next(cell for cell in plan.cells if cell.task == "discovery")
    ledger = StudyLedger(directory, max_usd=plan.cap)
    transport = BenchTransport()

    counts = bench._run_task(
        plan, cell, ledger, credentials, transport, BenchModel([]), None
    )
    assert counts["blocked"] == 1
    assert not transport.calls
    assert bench.read_json(bench.cell_path(directory, cell, arm))["status"] == "blocked"


def test_structured_overrun_warns_before_meter_refuses_settlement(inputs, caplog):
    _, directory, _, resolver = inputs
    arm = bench.EXA_PEOPLE
    ledger = StudyLedger(directory, max_usd="20")
    meter = billing.Meter(ledger, arm, Decimal("20"), DAY)
    runner = bench.StructuredArms(
        transport=BenchTransport(), resolver=resolver, ledger=meter
    )
    with pytest.raises(
        PersonaError, match="reconciled charge exceeded its reservation"
    ):
        runner._paid_request(
            arm, 0.005, "https://api.exa.ai/search", {"x-api-key": EXA_KEY}, {}
        )
    assert f"{arm} provider charged above its reservation" in caplog.text
    assert ledger.total() == Decimal("0.008")


def test_arm_cap_counts_pending_reservations_across_processes(inputs):
    _, directory, _, _ = inputs
    cap = "20"
    first = StudyLedger(directory, max_usd=cap)
    attempt = first.reserve("recipe.default", "0.02", arm_max_usd="0.03")
    other = StudyLedger(directory, max_usd=cap)
    assert other.reserve("recipe.default", "0.02", arm_max_usd="0.03") is None
    assert other.reserve("exa.people", "0.02", arm_max_usd="0.03") is not None
    first.settle(attempt, "0.007")
    assert other.reserve("recipe.default", "0.02", arm_max_usd="0.03") is not None


def test_bounded_model_reconciles_reported_usage_and_blocks_when_reservation_wont_fit(
    inputs,
):
    _, directory, _, _ = inputs
    ledger = StudyLedger(directory, max_usd="1")

    class ModelTransport(Transport):
        def request(self, method, url, *, headers, json_body, timeout_seconds):
            self.calls.append((method, url, headers, json_body))
            assert ledger.total() > Decimal("0.003")
            return HttpResponse(
                200,
                {
                    "usage": {"prompt_tokens": 70, "completion_tokens": 10},
                    "choices": [{"message": {"content": '{"claims": []}'}}],
                },
            )

    transport = ModelTransport()
    resolver = CredentialResolver(environ={"SEW_OPENAI_API_KEY": "fake-model-test-key"})
    model = billing.JsonModel(MODEL, transport, resolver)
    with pytest.raises(billing.CallBlocked):
        model.ask(
            {"instructions": "Example"},
            billing.Meter(ledger, "recipe.default", "0.001", DAY),
        )
    assert not transport.calls and ledger.total() == 0
    assert model.ask(
        {"instructions": "Example"},
        billing.Meter(ledger, "recipe.default", "0.01", DAY),
    ) == {"claims": []}
    assert ledger.total() == Decimal("0.000044")


def _collect(execute):
    plan = type("Plan", (), {"day": DAY, "optouts": None})()
    cell = type("Cell", (), {"task": "discovery", "subject": "fixture-persona"})()
    return bench.collect_steps(plan, cell, ["exa.search"], execute, None)[2]


@pytest.mark.parametrize(
    ("raised", "status", "reason"),
    [
        (billing.CallBlocked("raw blocked text"), "blocked", "call_blocked"),
        (
            CredentialUnavailable("raw secret-token"),
            "unavailable",
            "credential_unavailable",
        ),
        (ArmError("raw secret-token"), "failed", "arm_error"),
        (PersonaError("raw page content"), "failed", "persona_error"),
        (OSError("raw vendor text"), "failed", "io_error"),
        (ValueError("raw vendor text"), "failed", "invalid_data"),
    ],
)
def test_failed_step_saves_a_reason_code_never_the_message(raised, status, reason):
    def execute(step):
        raise raised

    outcomes = _collect(execute)
    expected = {"arm": "exa.search", "status": status, "reason": reason}
    if status == "failed":
        # A failed step names the exception class and a stage, never the message.
        expected |= {"error_class": type(raised).__name__, "stage": "search"}
    assert outcomes == [expected]
    assert "raw" not in json.dumps(outcomes)


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        ("extractor_invalid_claims", "extractor_invalid_claims"),
        ("post_step_http_429", "post_step_http_429"),
        ("http_503", "http_503"),
        ("post_step_timeout", "post_step_timeout"),
        ("missing_credential", "missing_credential"),
        ("run_failed", "async_run_failed"),
        ("something the vendor said", "provider_error"),
        ("http_99999", "provider_error"),
        (None, "unspecified"),
    ],
)
def test_search_errors_map_into_the_fixed_reason_vocabulary(error, reason):
    def execute(step):
        return bench.step_result("failed", [], [], bench.step_reason(error))

    assert _collect(execute)[0]["reason"] == reason


@pytest.mark.parametrize("rows", [
    [],
    [{
        "task": "discovery", "persona_or_subject": "fixture-persona",
        "field": "unknown_field", "value": "ignored", "as_of": None,
        "source_url": "https://example.com/public",
    }],
])
def test_ok_step_without_usable_evidence_saves_a_reason(rows):
    assert _collect(lambda step: ("ok", rows, [])) == [
        {"arm": "exa.search", "status": "ok", "reason": "no_usable_evidence"}
    ]


def test_not_applicable_steps_keep_their_saved_shape():
    assert _collect(lambda step: ("not_applicable", [], [])) == [
        {"arm": "exa.search", "status": "not_applicable"}
    ]


def test_a_plain_three_tuple_step_saves_an_unspecified_reason():
    assert _collect(lambda step: ("failed", [], [])) == [
        {
            "arm": "exa.search",
            "status": "failed",
            "reason": "unspecified",
            "error_class": "ProviderError",
            "stage": "search",
        }
    ]


def test_search_arm_failure_reaches_the_saved_cell(inputs, monkeypatch):
    _, _, _, resolver = inputs
    plan = plan_for(inputs)
    arm = "exa.search"
    credentials = bench.credentials_for(resolver, plan.profiles)
    cell = next(cell for cell in plan.cells if cell.task == "discovery")
    query = bench._task_request(plan, cell, credentials)
    meter = billing.Meter(None, arm, plan.arm_cap, DAY)
    monkeypatch.setattr(bench, "search_bounds", lambda _profile: ("0.01",))
    monkeypatch.setattr(
        bench,
        "run_search_arm",
        lambda *_a, **_k: SearchResult(
            "failed", "extractor_invalid_claims", Evidence((), ()), {}, 0.0
        ),
    )

    def execute(step):
        return bench._execute_step(
            plan,
            cell,
            step,
            meter,
            None,
            None,
            credentials,
            query,
            None,
            None,
            writer_block_reason=None,
        )

    result = bench._cell_result(plan, cell, arm, execute, meter, credentials)
    assert result["status"] == "failed"
    assert result["steps"] == [
        {
            "arm": arm,
            "status": "failed",
            "reason": "extractor_invalid_claims",
            "error_class": "InvalidExtractorClaims",
            "stage": "extract",
        }
    ]


def _saved_cell(inputs, task, arm, *, cap=None, accounts=None):
    _, _, _, resolver = inputs
    plan = plan_for(inputs)
    credentials = bench.credentials_for(resolver, plan.profiles)
    cell = next(cell for cell in plan.cells if cell.task == task)
    if accounts:
        cell = replace(cell, creator=replace(cell.creator, accounts=accounts))
    query = bench._task_request(plan, cell, credentials)
    ledger = None if cap is None else StudyLedger(plan.directory, max_usd=cap)
    meter = billing.Meter(ledger, arm, plan.arm_cap, DAY)

    def execute(step):
        return bench._execute_step(
            plan,
            cell,
            step,
            meter,
            None,
            None,
            credentials,
            query,
            None,
            None,
            writer_block_reason=None,
        )

    return bench._cell_result(plan, cell, arm, execute, meter, credentials)


def _assert_blocked_steps_explained(result, reason):
    blocked = [step for step in result["steps"] if step["status"] == "blocked"]
    assert blocked and all(step.get("reason") == reason for step in blocked)


UNPINNED = "tavily.search"


@pytest.fixture
def unpinned(monkeypatch):
    """A bench arm whose request shape has no billing pin."""
    monkeypatch.delitem(billing._SHAPES, UNPINNED)
    return UNPINNED


def test_unpinned_billing_shape_is_blocked_with_its_own_reason(inputs, unpinned):
    arm = unpinned
    assert billing.search_bounds(bench.load_search_profiles()[arm]) == ()
    result = _saved_cell(inputs, "discovery", arm)
    assert result["status"] == "blocked"
    assert result["steps"] == [
        {"arm": arm, "status": "blocked", "reason": "billing_shape_unpinned"}
    ]


def test_search_transport_refuses_unpinned_billing_before_reserving_or_sending(
    unpinned,
):
    arm = unpinned
    profile = bench.load_search_profiles()[arm]
    transport = Transport()
    meter = billing.Meter(None, arm, Decimal("1"), day=None)
    wrapper = billing.SearchTransport(transport, profile, meter)

    with pytest.raises(billing.BillingShapeUnpinned):
        wrapper.request(
            profile.method, profile.endpoint, headers={}, json_body={}, timeout_seconds=1
        )
    assert not transport.calls
    assert not wrapper.submitted


@pytest.fixture
def research_cell(inputs, unpinned):
    plan = plan_for(inputs)
    arm = unpinned
    execution = research._Execution(plan.optouts, plan.profiles, plan.tools, MODEL, DAY)
    recipe = Recipe("test", None, "", {"discovery": (arm,)})
    credentials = bench.credentials_for(
        CredentialResolver(environ={"SEW_TAVILY_API_KEY": "fixture-tavily-key"}),
        plan.profiles,
    )
    runner = research._Research(
        execution, recipe, None, plan.arm_cap, credentials, Transport(), None, None
    )
    cell = next(cell for cell in plan.cells if cell.task == "discovery")
    return runner, cell


@pytest.mark.parametrize(
    ("error", "reason"),
    [(billing.CallBlocked, "call_blocked"), (PersonaError, "persona_error")],
)
def test_research_cell_records_blocked_task_request(
    research_cell, monkeypatch, error, reason
):
    runner, cell = research_cell

    def refuse(*_):
        raise error("internal task request details")

    monkeypatch.setattr(research, "_task_request", refuse)
    assert runner.cell(cell) == []
    assert runner.outcomes[cell.task] == [{"status": "blocked", "reason": reason}]
    assert not runner.transport.calls


def test_research_cell_records_blocked_unpinned_billing(research_cell):
    runner, cell = research_cell

    assert runner.cell(cell) == []
    assert runner.outcomes[cell.task] == [
        {"arm": UNPINNED, "status": "blocked", "reason": "billing_shape_unpinned"}
    ]
    assert not runner.transport.calls


def test_spend_cap_block_keeps_the_call_blocked_reason(inputs, monkeypatch):
    monkeypatch.setattr(bench, "search_bounds", lambda _profile: ("0.01",))

    def capped(*_a, **_k):
        raise billing.CallBlocked("study or arm balance cannot cover the next call")

    monkeypatch.setattr(bench, "run_search_arm", capped)
    result = _saved_cell(inputs, "discovery", "exa.search")
    assert result["steps"] == [
        {"arm": "exa.search", "status": "blocked", "reason": "call_blocked"}
    ]


def test_unapproved_firecrawl_tool_is_blocked_with_a_reason(inputs):
    result = _saved_cell(
        inputs,
        "content",
        "firecrawl.structured",
        accounts=(PublicAccount("twitter", "example_voice"),),
    )
    assert result["status"] == "blocked"
    _assert_blocked_steps_explained(result, "tool_not_approved")


def test_every_blocked_or_unavailable_step_in_a_cell_has_a_valid_reason(inputs):
    # With a near-empty study cap and no approved tools, every seed-recipe step is
    # blocked, unavailable or not applicable.
    for task in ("discovery", "metrics", "content", "communities", "org_signals"):
        result = _saved_cell(inputs, task, bench.RECIPE_ARM, cap=Decimal("0.000001"))
        for step in result["steps"]:
            if step["status"] in {"blocked", "unavailable"}:
                assert bench.valid_step_reason(step.get("reason"))
                assert step["reason"] != "unspecified"


def test_perplexity_sonar_is_not_a_persona_bench_arm():
    # Retired by PRBFIX-02: no billing pin, so every cell blocked.
    assert "perplexity.sonar" not in bench.load_search_profiles()
    assert "perplexity.sonar" not in bench.recipe_executors()
    assert "perplexity.sonar" not in plan_for_arms()


def plan_for_arms():
    study = load_study_set(FIXTURES / "synthetic-study.yaml")
    plan = bench.plan_run(
        study,
        Path("unused-run-dir"),
        recipe_path=module_root() / bench.SEED,
        resolver=CredentialResolver(environ={}),
        extractor_model=MODEL,
        max_usd="20",
    )
    return plan.pin["arms"]


def test_perplexity_sonar_is_not_in_the_default_recipe():
    from sew.persona.recipe import load_recipe

    recipe = load_recipe(
        module_root() / bench.SEED, bench.recipe_executors()
    )
    assert "perplexity.sonar" not in {
        step for steps in recipe.tasks.values() for step in steps
    }


def test_same_day_resume_keeps_the_pre_retirement_sonar_pin(inputs):
    _, directory, _, resolver = inputs
    fresh = plan_for(inputs)
    arm = "perplexity.sonar"
    original_pin = deepcopy(fresh.pin)
    assert original_pin.pop("method_version") == 2
    original_pin["profiles"][arm] = (
        "1dc4181c5bc44fe7b405b8bbebe7e005329bfc801849ff72ae9b1213fdba6c30"
    )
    original_pin["arms"] = sorted([*fresh.pin["arms"][:-1], arm]) + ["recipe.default"]
    bench.atomic_write_json(directory / "manifest.json", original_pin)
    missing = bench.cell_path(directory, fresh.cells[0], arm)
    for cell in fresh.cells:
        for prior_arm in original_pin["arms"]:
            path = bench.cell_path(directory, cell, prior_arm)
            if path != missing:
                bench.atomic_write_json(path, {"status": "ok"})

    resumed = plan_for(inputs)
    assert resumed.pin == original_pin
    assert resumed.method_version == 1
    transport = BenchTransport()
    with pytest.raises(PersonaError, match="matching approved"):
        bench.run(resumed, approved=fresh.pin, transport=transport, resolver=resolver)
    counts = bench.run(resumed, transport=transport, resolver=resolver, model=BenchModel([]))
    assert counts["cells_by_status"] == {"resumed": 54, "blocked": 1}
    assert bench.read_json(missing)["steps"] == [
        {"arm": arm, "status": "blocked", "reason": "billing_shape_unpinned"}
    ]
    assert bench.read_json(directory / "manifest.json") == original_pin
    assert not transport.calls


def test_resume_saves_both_a_previous_reservation_and_the_new_cell_cost(inputs, monkeypatch):
    _, directory, _, resolver = inputs
    plan = plan_for(inputs)
    arm = "exa.search"
    cell = plan.cells[0]
    plan.pin["arms"] = [arm]
    credentials = bench.credentials_for(resolver, plan.profiles)
    ledger = StudyLedger(directory, max_usd=plan.cap)
    path = bench.cell_path(directory, cell, arm)
    write = bench.atomic_write_json

    def interrupt(*args):
        raise KeyboardInterrupt

    def execute(_plan, _cell, step, meter, *_args, **_kwargs):
        meter.reserve(step, "0.02")
        return bench.step_result("failed", [], [], "provider_error")

    def run_task():
        bench._run_task(plan, cell, ledger, credentials, None, None, None)

    monkeypatch.setattr(bench, "_execute_step", execute)
    monkeypatch.setattr(bench, "atomic_write_json", interrupt)
    with pytest.raises(KeyboardInterrupt):
        run_task()
    assert not path.exists()
    assert ledger.total() == Decimal("0.02")

    monkeypatch.setattr(bench, "atomic_write_json", write)
    run_task()
    assert bench.read_json(path)["cost"] == {
        "usd": 0.04, "unreconciled_usd": 0.04, "credits": 0.0,
    }
    run_task()
    assert ledger.total() == Decimal("0.04")


def test_reply_shapes_reach_the_saved_step_without_content(inputs, monkeypatch):
    monkeypatch.setattr(bench, "search_bounds", lambda _profile: ("0.01",))
    shapes = ({"type": "object", "keys": ["items"]}, {"type": "array"})
    monkeypatch.setattr(
        bench,
        "run_search_arm",
        lambda *_a, **_k: SearchResult(
            "failed", "extractor_invalid_claims", Evidence((), ()), {}, 0.0, shapes
        ),
    )
    result = _saved_cell(inputs, "discovery", "exa.search")
    assert result["steps"] == [
        {
            "arm": "exa.search",
            "status": "failed",
            "reason": "extractor_invalid_claims",
            "reply_shapes": list(shapes),
            "error_class": "InvalidExtractorClaims",
            "stage": "extract",
        }
    ]


# --- Subscription writer and extractor (`persona run --extractor-harness`) ---

HARNESS_MODEL = "claude-sonnet-5-5"
HARNESS_FLAGS = {
    "extractor_model": HARNESS_MODEL,
    "extractor_harness": "claude-code",
    "harness_auth": "broker",
    "claude_broker_provider": "claude-code",
}


class HarnessFake:
    """A subscription harness transport: payload in, one JSON object out."""

    def __init__(self, seen):
        self.seen = seen

    def __call__(self, payload, *, before_dispatch):
        before_dispatch()
        self.seen.append(payload)
        if "objective" in payload.get("response_contract", {}):
            return {
                "objective": "find the public profile",
                "keyword_queries": ["example voice public profile"],
            }
        return BenchModel([]).reply(payload)


class LoggingResolver(CredentialResolver):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.asked = []

    def resolve(self, provider, *args, **kwargs):
        self.asked.append(provider)
        return super().resolve(provider, *args, **kwargs)


class _Unexpected(Transport):
    def request(self, method, url, *, headers, json_body, timeout_seconds):
        self.calls.append((method, url, dict(headers), json_body))
        return HttpResponse(500, {})


def _harness_factory(seen, made):
    def factory(harness, model):
        made.append((harness, model))
        return HarnessFake(seen)

    return factory


@pytest.fixture
def reservations(monkeypatch):
    labels = []
    original = billing.Meter.reserve

    def reserve(self, label, usd):
        labels.append(label)
        return original(self, label, usd)

    monkeypatch.setattr(billing.Meter, "reserve", reserve)
    return labels


def test_harness_extractor_runs_through_the_transport_without_dollars_or_openai_key(
    inputs, reservations
):
    _, directory, _, resolver = inputs
    logging_resolver = LoggingResolver(
        environ={"SEW_EXA_API_KEY": EXA_KEY, "SEW_YOUTUBE_API_KEY": "fake-youtube-test-key"}
    )
    plan = plan_for(inputs, **HARNESS_FLAGS)
    transport, seen, made = BenchTransport(), [], []

    outcome = bench.run(
        plan,
        approved=plan.pin,
        transport=transport,
        resolver=logging_resolver,
        harness_transport=_harness_factory(seen, made),
    )

    assert made == [("claude-code", HARNESS_MODEL)]
    assert any(p["instructions"] == evidence.EXTRACT for p in seen)
    assert all(p["framing"] == billing.MODEL_FRAMING for p in seen)
    assert "model" not in reservations
    assert "openai" not in logging_resolver.asked
    assert outcome["study_committed_usd"] != "0"  # search calls are still paid
    search_cell = bench.read_json(
        directory / "cells/discovery-example-persona/exa.search.json"
    )
    assert any(row["field"] == "followers" for row in search_cell["records"])


def test_harness_query_writer_goes_through_the_transport_without_dollars(
    inputs, reservations
):
    _, directory, _, resolver = inputs
    plan = plan_for(inputs, **HARNESS_FLAGS)
    arm = "parallel.search"
    plan.pin["arms"] = [arm]
    credentials = bench.credentials_for(resolver, plan.profiles, openai=False)
    credentials.credentials[plan.profiles[arm].credential] = ("fixture", "test")
    cell = next(cell for cell in plan.cells if cell.task == "discovery")
    seen = []
    model = billing.HarnessModel(HarnessFake(seen), "claude-code", HARNESS_MODEL)

    bench._run_task(
        plan,
        cell,
        StudyLedger(directory, max_usd=plan.cap),
        credentials,
        _Unexpected(),
        model,
        None,
    )

    assert [p for p in seen if "objective" in p.get("response_contract", {})]
    assert "model" not in reservations


def test_harness_plan_estimates_no_model_dollars_and_checks_the_model_id(inputs):
    api = plan_for(inputs)
    harness = plan_for(inputs, **HARNESS_FLAGS)
    stage = "estimated_spend_by_stage_usd"
    assert Decimal(harness.view[stage]["arm_run"]) < Decimal(api.view[stage]["arm_run"])
    for bad in ("bad model!", "", None):
        with pytest.raises(PersonaError, match="pinned model id"):
            plan_for(inputs, **{**HARNESS_FLAGS, "extractor_model": bad})
    with pytest.raises(PersonaError, match="needs broker or account auth"):
        plan_for(inputs, **{**HARNESS_FLAGS, "harness_auth": None})
    with pytest.raises(PersonaError, match="must be claude-code"):
        plan_for(inputs, **{**HARNESS_FLAGS, "extractor_harness": "other"})
    with pytest.raises(PersonaError, match="needs an extractor harness"):
        plan_for(inputs, harness_auth="broker")
    with pytest.raises(PersonaError, match="no verified request bounds"):
        plan_for(inputs, extractor_model=HARNESS_MODEL)


def test_manifest_records_the_extractor_basis_and_the_api_pin_is_unchanged(inputs):
    _, directory, _, resolver = inputs
    plan = plan_for(inputs, **HARNESS_FLAGS)
    bench.run(
        plan,
        approved=plan.pin,
        transport=BenchTransport(),
        resolver=resolver,
        harness_transport=_harness_factory([], []),
    )
    manifest = json.loads((directory / "manifest.json").read_text())
    assert manifest["extractor_model"] == HARNESS_MODEL
    assert manifest["extractor_harness"] == {
        "harness": "claude-code",
        "harness_auth": "broker",
        "claude_broker_provider": "claude-code",
    }
    assert "extractor_harness" not in plan_for(inputs).pin


def test_run_started_on_one_extractor_basis_refuses_another(inputs):
    _, directory, _, resolver = inputs
    harness = plan_for(inputs, **HARNESS_FLAGS)
    transport, made = BenchTransport(), []
    factory = _harness_factory([], made)
    bench.run(
        harness,
        approved=harness.pin,
        transport=transport,
        resolver=resolver,
        harness_transport=factory,
    )
    calls = len(transport.calls)

    api = plan_for(inputs)
    for approved in (api.pin, None):
        with pytest.raises(PersonaError, match="started on the claude-code subscription"):
            bench.run(
                api,
                approved=approved,
                transport=transport,
                resolver=resolver,
                model=BenchModel([]),
            )
    account = plan_for(
        inputs,
        **{**HARNESS_FLAGS, "harness_auth": "account", "claude_broker_provider": None},
    )
    with pytest.raises(PersonaError, match=r"\(broker auth.*cannot resume on .*\(account auth\)"):
        bench.run(
            account,
            approved=account.pin,
            transport=transport,
            resolver=resolver,
            harness_transport=factory,
        )
    # The same basis resumes without a new call.
    outcome = bench.run(
        plan_for(inputs, **HARNESS_FLAGS),
        transport=transport,
        resolver=resolver,
        harness_transport=factory,
    )
    assert outcome["cells_by_status"] == {"resumed": 50}
    assert len(transport.calls) == calls


def test_an_api_run_refuses_to_resume_on_the_harness(inputs):
    _, directory, _, resolver = inputs
    api = plan_for(inputs)
    directory.mkdir()
    (directory / "manifest.json").write_text(json.dumps(api.pin))
    transport = BenchTransport()
    harness = plan_for(inputs, **HARNESS_FLAGS)
    with pytest.raises(PersonaError, match="started on the paid OpenAI extractor"):
        bench.run(
            harness,
            approved=harness.pin,
            transport=transport,
            resolver=resolver,
            harness_transport=_harness_factory([], []),
        )
    assert not transport.calls


def test_a_harness_run_needs_a_transport_and_stops_on_a_signed_out_subscription(
    inputs,
):
    _, directory, _, resolver = inputs
    plan = plan_for(inputs, **HARNESS_FLAGS)
    transport = BenchTransport()
    with pytest.raises(PersonaError, match="needs a harness transport"):
        bench.run(plan, approved=plan.pin, transport=transport, resolver=resolver)

    def signed_out(harness, model):
        def call(payload, *, before_dispatch):
            before_dispatch()
            raise billing.JudgeTransportError("subscription_login_required")

        return call

    with pytest.raises(billing.SubscriptionLoginError):
        bench.run(
            plan,
            approved=plan.pin,
            transport=transport,
            resolver=resolver,
            harness_transport=signed_out,
        )
    # The failed extraction stopped the run before any cell was saved as failed.
    assert not list((directory / "cells").glob("*/exa.search.json"))


def test_without_the_flags_the_openai_extractor_is_unchanged(inputs, reservations):
    _, _, _, resolver = inputs
    logging_resolver = LoggingResolver(
        environ={"SEW_EXA_API_KEY": EXA_KEY, "SEW_YOUTUBE_API_KEY": "fake-youtube-test-key"}
    )
    plan = plan_for(inputs)
    bench.run(
        plan,
        approved=plan.pin,
        transport=BenchTransport(),
        resolver=logging_resolver,
        model=BenchModel([]),
    )
    assert "openai" in logging_resolver.asked
    assert "model" in reservations


def _cli_run_args(study, directory, seed, *extra):
    return [
        "persona",
        "run",
        "--set",
        study.set_id,
        "--run-dir",
        str(directory),
        "--max-usd",
        "20",
        "--recipe",
        str(seed),
        *extra,
    ]


def test_cli_harness_flags_build_the_json_harness_transport(inputs, monkeypatch, capsys):
    study, directory, seed, _ = inputs
    monkeypatch.setattr("sew.persona.catalog.load_set", lambda _: study)
    monkeypatch.setenv("SEW_LIVE", "1")
    monkeypatch.setattr(cli, "LIVE_ENV", "SEW_LIVE")
    monkeypatch.setattr(
        cli.broker_auth, "auth_source", lambda requested=None, *a, **k: requested
    )
    built, captured = [], {}

    class Transport_:
        def __init__(self, **kwargs):
            built.append(kwargs)

    monkeypatch.setattr(cli, "HarnessJudgeTransport", Transport_)

    def fake_run(plan, *, approved=None, harness_transport=None, **_):
        captured["plan"], captured["factory"] = plan, harness_transport
        return {"cells_by_status": {}}

    monkeypatch.setattr(bench, "run", fake_run)
    flags = [
        "--extractor-model",
        HARNESS_MODEL,
        "--extractor-harness",
        "claude-code",
        "--harness-auth",
        "broker",
        "--claude-broker-provider",
        "claude-code",
    ]
    assert cli.main(_cli_run_args(study, directory, seed, *flags)) == 0
    pin = captured["plan"].pin
    assert pin["extractor_harness"] == {
        "harness": "claude-code",
        "harness_auth": "broker",
        "claude_broker_provider": "claude-code",
    }
    captured["factory"]("claude-code", HARNESS_MODEL)
    assert built[0]["contract"] == "json"
    assert built[0]["subscription_only"] is True
    assert built[0]["harness_id"] == "claude-code"
    assert built[0]["model_id"] == HARNESS_MODEL
    assert built[0]["harness_auth"] == "broker"
    assert built[0]["claude_broker_provider"] == "claude-code"

    # Without the flags the API path gets no harness transport.
    assert (
        cli.main(_cli_run_args(study, directory, seed, "--extractor-model", MODEL)) == 0
    )
    assert captured["factory"] is None
    assert "extractor_harness" not in captured["plan"].pin


def test_cli_harness_auth_flags_need_a_harness(inputs, monkeypatch, capsys):
    study, directory, seed, _ = inputs
    monkeypatch.setattr("sew.persona.catalog.load_set", lambda _: study)
    for flag in (
        ["--harness-auth", "broker"],
        ["--claude-broker-provider", "claude-code"],
    ):
        argv = _cli_run_args(
            study, directory, seed, "--extractor-model", MODEL, "--dry-run", *flag
        )
        assert cli.main(argv) == 2
        assert "need --extractor-harness" in capsys.readouterr().err


# --- PRBFIX-02: the query writer explains its failures ---

PLANTED = "PLANTED-REPLY-TEXT"
GOOD_QUERIES = {
    "objective": "find public professional voices on agent testing",
    "keyword_queries": ["agent testing public voices", "example agent testing"],
}


class TextHarness:
    """A harness transport that, like the CLI's, accepts only a bare JSON object.

    A fenced block or prose around the object is a `response_not_json` failure.
    The last reply repeats once the list runs out.
    """

    def __init__(self, replies):
        self.replies = list(replies)
        self.seen = []

    def __call__(self, payload, *, before_dispatch):
        before_dispatch()
        self.seen.append(payload)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        try:
            answer = json.loads(reply)
        except ValueError:
            raise JudgeTransportError("response_not_json", retryable_reply=True) from None
        if not isinstance(answer, dict):
            raise JudgeTransportError("response_not_object")
        return answer


FENCED = "```json\n" + json.dumps(GOOD_QUERIES) + "\n```"
PROSE = "Here are the queries you asked for: " + json.dumps(GOOD_QUERIES)
WRITER_ARM = "parallel.search"


def _writer_setup(inputs, replies):
    _, directory, _, resolver = inputs
    plan = plan_for(inputs, **HARNESS_FLAGS)
    plan.pin["arms"] = [WRITER_ARM]
    credentials = bench.credentials_for(resolver, plan.profiles, openai=False)
    credentials.credentials[plan.profiles[WRITER_ARM].credential] = ("fixture", "test")
    cell = next(cell for cell in plan.cells if cell.task == "discovery")
    fake = TextHarness(replies)
    model = billing.HarnessModel(fake, "claude-code", HARNESS_MODEL)
    return plan, credentials, cell, fake, model, directory


@pytest.mark.parametrize(
    "error_type", [billing.CallBlocked, billing.SubscriptionLoginError]
)
def test_research_writer_run_controls_are_not_retried(inputs, monkeypatch, error_type):
    plan, credentials, cell, _, model, _ = _writer_setup(inputs, [])
    execution = research._Execution(plan.optouts, plan.profiles, plan.tools, MODEL, DAY)
    recipe = Recipe("test", None, "", {"discovery": (WRITER_ARM,)})
    transport = Transport()
    runner = research._Research(
        execution, recipe, None, plan.arm_cap, credentials, transport, model, None
    )
    error = error_type("writer cannot dispatch")
    calls = []

    def refuse(payload, meter):
        calls.append(payload)
        raise error

    monkeypatch.setattr(model, "ask", refuse)
    if error_type is billing.SubscriptionLoginError:
        with pytest.raises(billing.SubscriptionLoginError) as raised:
            runner.cell(cell)
        assert raised.value is error
        assert not runner.outcomes
    else:
        assert runner.cell(cell) == []
        assert runner.outcomes[cell.task] == [
            {"arm": WRITER_ARM, "status": "blocked", "reason": "call_blocked"}
        ]
    assert len(calls) == 1
    assert not transport.calls


@pytest.mark.parametrize("flow", ["run", "research"])
@pytest.mark.parametrize("arm", [WRITER_ARM, "exa.search"], ids=["writer", "extractor"])
def test_injected_codex_approval_is_blocked_without_retry(inputs, flow, arm):
    _, directory, _, _ = inputs
    plan = plan_for(inputs)
    plan.pin["arms"] = [arm]
    cell = next(cell for cell in plan.cells if cell.task == "discovery")
    resolver = CredentialResolver(
        environ={"SEW_EXA_API_KEY": EXA_KEY, "SEW_PARALLEL_WEB_API_KEY": "fixture-key"}
    )
    fake = TextHarness([JudgeTransportError("approval_requested")])
    model = billing.HarnessModel(fake, "codex", MODEL)
    transport = BenchTransport()

    if flow == "run":
        bench.run(
            replace(plan, cells=(cell,)),
            approved=plan.pin,
            resolver=resolver,
            transport=transport,
            model=model,
        )
        outcomes = bench.read_json(bench.cell_path(directory, cell, arm))["steps"]
    else:
        execution = research._Execution(
            plan.optouts, plan.profiles, plan.tools, MODEL, DAY
        )
        recipe = Recipe("test", None, "", {"discovery": (arm,)})
        ledger = research._PackLedger(
            directory.parent / "research-ledger.json", plan.cap
        )
        credentials = bench.credentials_for(resolver, plan.profiles)
        runner = research._Research(
            execution, recipe, ledger, plan.cap, credentials, transport, model, None
        )
        assert runner.cell(cell) == []
        outcomes = runner.outcomes[cell.task]

    assert outcomes == [
        {"arm": arm, "status": "blocked", "reason": "approval_requested"}
    ]
    assert len(fake.seen) == 1
    if arm == WRITER_ARM:
        assert not transport.calls


def _write(inputs, replies):
    plan, credentials, cell, fake, model, _ = _writer_setup(inputs, replies)
    meter = billing.Meter(None, WRITER_ARM, plan.arm_cap, DAY)
    outcome = bench.write_queries_for(
        bench._task_request(plan, cell, credentials),
        [plan.profiles[WRITER_ARM]],
        lambda payload: model.ask(payload, meter),
        credentials,
        plan.optouts,
    )
    return outcome, fake


def _saved_writer_step(inputs, replies):
    plan, credentials, cell, fake, model, directory = _writer_setup(inputs, replies)
    bench._run_task(
        plan,
        cell,
        StudyLedger(directory, max_usd=plan.cap),
        credentials,
        _Unexpected(),
        model,
        None,
    )
    path = bench.cell_path(directory, cell, WRITER_ARM)
    return bench.read_json(path)["steps"], path.read_text(), fake


@pytest.mark.parametrize("bad", [FENCED, PROSE], ids=["fenced", "prose-wrapped"])
def test_a_writer_reply_that_breaks_the_json_contract_gets_one_retry(inputs, bad):
    (written, failure), fake = _write(inputs, [bad, json.dumps(GOOD_QUERIES)])
    assert failure is None
    assert written["objective"] == GOOD_QUERIES["objective"]
    # One retry, and only the writer asked: no search was made.
    assert len(fake.seen) == 2
    assert all("objective" in p["response_contract"] for p in fake.seen)


@pytest.mark.parametrize(
    ("replies", "shapes"),
    [
        ([PROSE + PLANTED], [{"type": "not_json"}, {"type": "not_json"}]),
        (
            [json.dumps({"unexpected": PLANTED})],
            [
                {"type": "object", "keys": ["<redacted>"]},
                {"type": "object", "keys": ["<redacted>"]},
            ],
        ),
        (
            ['{"https://example.org/?token=synthetic-test": 1, "objective": 2}'],
            [{"type": "object", "keys": ["<redacted>", "objective"]}] * 2,
        ),
        (["[1, 2]"], [{"type": "not_object"}, {"type": "not_object"}]),
    ],
    ids=["prose", "wrong-keys", "url-key", "not-an-object"],
)
def test_two_bad_writer_replies_save_shapes_and_no_content(inputs, replies, shapes):
    steps, text, fake = _saved_writer_step(inputs, replies)
    assert steps == [
        {
            "arm": WRITER_ARM,
            "status": "unavailable",
            "reason": "query_writer_invalid_reply",
            "reply_shapes": shapes,
        }
    ]
    assert len(fake.seen) == 2
    assert PLANTED not in text
    assert "https://example.org" not in text


@pytest.mark.parametrize(
    ("objective", "tripped"),
    [
        ("Find voices. Skip contact details and personal topics.", "unsafe_text"),
        (f"Find voices {EXA_KEY}", "secret"),
    ],
)
def test_an_unsafe_writer_output_names_the_filter_and_never_the_text(
    inputs, objective, tripped
):
    reply = json.dumps({**GOOD_QUERIES, "objective": objective})
    (written, failure), _ = _write(inputs, [reply])
    assert written is None
    assert (failure.reason, failure.detail["filter"]) == (
        "query_writer_unsafe_output",
        tripped,
    )
    steps, text, _ = _saved_writer_step(inputs, [reply])
    assert steps == [
        {
            "arm": WRITER_ARM,
            "status": "unavailable",
            "reason": "query_writer_unsafe_output",
            "filter": tripped,
        }
    ]
    assert objective not in text and EXA_KEY not in text


def test_a_writer_that_raises_saves_the_exception_class_only(inputs):
    steps, text, _ = _saved_writer_step(inputs, [KeyError(PLANTED)])
    assert steps == [
        {
            "arm": WRITER_ARM,
            "status": "unavailable",
            "reason": "query_writer_error",
            "error_class": "KeyError",
        }
    ]
    assert PLANTED not in text


def test_a_transport_failure_is_a_writer_error_not_an_invalid_reply(inputs):
    steps, _, _ = _saved_writer_step(inputs, [JudgeTransportError("timed_out")])
    assert steps[0]["reason"] == "query_writer_error"
    assert "reply_shapes" not in steps[0]


def test_query_writer_unavailable_is_kept_for_no_writer(inputs):
    resolver = CredentialResolver(environ={"SEW_PARALLEL_WEB_API_KEY": "fixture-key"})
    result = _saved_cell((*inputs[:3], resolver), "discovery", WRITER_ARM)
    assert result["steps"] == [
        {"arm": WRITER_ARM, "status": "unavailable", "reason": "query_writer_unavailable"}
    ]


def test_missing_parallel_key_takes_precedence_over_writer_availability(inputs):
    plan, credentials, cell, fake, model, directory = _writer_setup(inputs, [])
    del credentials.credentials[plan.profiles[WRITER_ARM].credential]
    bench._run_task(
        plan,
        cell,
        StudyLedger(directory, max_usd=plan.cap),
        credentials,
        _Unexpected(),
        model,
        None,
    )
    saved = bench.read_json(bench.cell_path(directory, cell, WRITER_ARM))
    assert saved["steps"] == [
        {"arm": WRITER_ARM, "status": "unavailable", "reason": "missing_credential"}
    ]
    assert not fake.seen


# --- PRBFIX-02: failed steps explain themselves ---


def _search_cell(inputs, transport, model, arm="exa.search"):
    _, directory, _, resolver = inputs
    plan = plan_for(inputs)
    credentials = bench.credentials_for(resolver, plan.profiles)
    cell = next(cell for cell in plan.cells if cell.task == "discovery")
    query = bench._task_request(plan, cell, credentials)
    meter = billing.Meter(
        StudyLedger(directory, max_usd=plan.cap), arm, plan.arm_cap, DAY
    )

    def execute(step):
        return bench._execute_step(
            plan,
            cell,
            step,
            meter,
            transport,
            model,
            credentials,
            query,
            None,
            None,
            writer_block_reason=None,
        )

    return bench._cell_result(plan, cell, arm, execute, meter, credentials)


class _RaisesAfterBilling(Transport):
    def request(self, method, url, *, headers, json_body, timeout_seconds):
        self.calls.append((method, url))
        raise PersonaError("PLANTED https://example.com/private?q=planted-query")


def test_a_search_that_raises_after_billing_saves_its_class_and_stage(inputs):
    result = _search_cell(inputs, _RaisesAfterBilling(), BenchModel([]))
    assert result["steps"] == [
        {
            "arm": "exa.search",
            "status": "failed",
            "reason": "persona_error",
            "error_class": "PersonaError",
            "stage": "search",
        }
    ]
    # The reservation made before the request is still unreconciled.
    assert result["cost"]["unreconciled_usd"] > 0
    assert "PLANTED" not in json.dumps(result) and "planted-query" not in json.dumps(result)


def test_an_extractor_that_raises_is_an_extract_stage_failure(inputs):
    class Failing(BenchModel):
        def ask(self, payload, meter):
            raise PersonaError("PLANTED model text")

    result = _search_cell(inputs, BenchTransport(), Failing([]))
    step = result["steps"][0]
    assert (step["reason"], step["error_class"], step["stage"]) == (
        "persona_error",
        "PersonaError",
        "extract",
    )
    assert "PLANTED" not in json.dumps(result)


def test_paid_extractor_timeout_preserves_the_limit_and_reservation(inputs):
    class ExtractorTimeout(BenchTransport):
        def request(self, method, url, *, headers, json_body, timeout_seconds):
            if url.endswith("/chat/completions"):
                assert timeout_seconds == 90
                raise TimeoutError("PLANTED transport detail")
            return super().request(
                method, url, headers=headers, json_body=json_body, timeout_seconds=timeout_seconds
            )

    transport = ExtractorTimeout()
    model = billing.JsonModel(
        MODEL, transport, CredentialResolver(environ={"SEW_OPENAI_API_KEY": "fixture-key"})
    )
    result = _search_cell(inputs, transport, model)
    assert result["steps"][0] == {
        "arm": "exa.search", "status": "failed", "reason": "persona_error",
        "error_class": "ModelRequestTimeout", "stage": "timeout", "timeout_seconds": 90,
    }
    assert result["cost"]["unreconciled_usd"] > 0
    assert "PLANTED" not in json.dumps(result)


def test_a_timeout_step_saves_the_limit_that_elapsed():
    raised = ArmError("PLANTED timed out", stage="timeout", timeout_seconds=300)

    def execute(step):
        raise raised

    [saved] = _collect(execute)
    assert saved == {
        "arm": "exa.search",
        "status": "failed",
        "reason": "arm_error",
        "error_class": "ArmError",
        "stage": "timeout",
        "timeout_seconds": 300,
    }


def test_structured_http_error_preserves_the_poll_stage(inputs):
    resolver = CredentialResolver(environ={"SEW_PARALLEL_WEB_API_KEY": "fixture-key"})
    plan = plan_for((*inputs[:3], resolver))
    arm = "parallel.task"
    credentials = bench.credentials_for(resolver, plan.profiles)
    cell = next(cell for cell in plan.cells if cell.task == "org_signals")
    query = bench._task_request(plan, cell, credentials)
    meter = billing.Meter(
        StudyLedger(plan.directory, max_usd=plan.cap), arm, plan.arm_cap, DAY
    )

    class ProviderUnavailable(Transport):
        def request(self, method, url, *, headers, json_body, timeout_seconds):
            if method == "POST":
                return HttpResponse(200, {"run_id": "fixture-run", "status": "queued"})
            return HttpResponse(503, {"private": "PLANTED"})

    def execute(step):
        return bench._execute_step(
            plan,
            cell,
            step,
            meter,
            ProviderUnavailable(),
            None,
            credentials,
            query,
            None,
            lambda _: None,
            writer_block_reason=None,
        )

    result = bench._cell_result(plan, cell, arm, execute, meter, credentials)
    assert result["steps"] == [
        {
            "arm": arm,
            "status": "failed",
            "reason": "arm_error",
            "error_class": "ProviderError",
            "stage": "poll",
        }
    ]
    assert "PLANTED" not in json.dumps(result)


def test_a_returned_timeout_carries_its_limit_through_the_cell():
    def execute(step):
        return bench.step_result(
            "failed",
            [],
            [],
            "poll_timeout",
            error_class="ProviderError",
            stage="timeout",
            timeout_seconds=1800.0,
        )

    [saved] = _collect(execute)
    assert (saved["stage"], saved["timeout_seconds"]) == ("timeout", 1800.0)


def test_failure_detail_outside_the_fixed_vocabulary_is_never_saved():
    assert bench._saved_detail(
        {
            "error_class": "not a class name!",
            "stage": "somewhere",
            "timeout_seconds": 5,
            "filter": "my own text",
        }
    ) == {}
    # A limit belongs to a timeout only.
    assert bench._saved_detail({"stage": "poll", "timeout_seconds": 5}) == {
        "stage": "poll"
    }


@pytest.mark.parametrize(
    ("reason", "stage"),
    [
        ("poll_timeout", "timeout"),
        ("post_step_timeout", "timeout"),
        ("post_step_http_429", "post_step"),
        ("async_run_failed", "poll"),
        ("http_503", "search"),
    ],
)
def test_a_failed_step_without_detail_gets_the_stage_its_reason_names(reason, stage):
    [saved] = _collect(lambda step: bench.step_result("failed", [], [], reason))
    assert saved["stage"] == stage


# --- PRBFIX-02: the plan lists the cells it already knows will block ---


def _tools():
    tools = {}
    for platform in ("linkedin", "x"):
        tools[platform, "profiles"] = AlexandriaTool(
            f"synthetic-{platform}",
            "user",
            "username",
            {"handle": "username", "followers": "followersCount"},
            6,
            rows_path="accounts",
        )
        tools[platform, "posts"] = AlexandriaTool(
            f"synthetic-{platform}",
            "posts",
            "username",
            {"source_url": "url", "is_quote": "quoted"},
            15,
            rows_path="items",
            limit_option="limit",
        )
    return tools


def _blocked(plan):
    return {(row["task"], row["arm"]): row for row in plan.view["known_blocked"]}


def _with_x_accounts(inputs):
    """The synthetic panel plus an X account, which Firecrawl's structured arm serves."""
    study, *rest = inputs
    panel = tuple(
        replace(
            creator,
            accounts=(*creator.accounts, PublicAccount("twitter", "example_voice")),
        )
        for creator in study.panel
    )
    return (replace(study, panel=panel), *rest)


def test_the_plan_lists_recipe_cells_that_block_without_firecrawl_tools(inputs):
    plan = plan_for(_with_x_accounts(inputs))
    blocked = _blocked(plan)
    for task in ("metrics", "content"):
        assert blocked[task, "firecrawl.structured"]["reason"] == "tool_not_approved"
        assert blocked[task, bench.RECIPE_ARM] == {
            "task": task,
            "arm": bench.RECIPE_ARM,
            "reason": "recipe_steps_blocked",
            "cells": 1,
            "steps": {"firecrawl.structured": "tool_not_approved"},
        }
    assert (
        plan.view["known_blocked_cells"]
        == sum(row["cells"] for row in plan.view["known_blocked"])
        > 0
    )
    # The plan reports and never refuses.
    assert plan.view["fits_cap"] is True


def test_reviewed_firecrawl_contracts_clear_the_tool_blocks(inputs):
    with_x = _with_x_accounts(inputs)
    plan = plan_for(with_x, firecrawl_tools=_tools())
    # With the contracts but no Firecrawl key, the block is the missing credential.
    assert _blocked(plan)["metrics", "firecrawl.structured"]["reason"] == (
        "credential_unavailable"
    )
    keyed = (
        *with_x[:3],
        CredentialResolver(
            environ={"SEW_EXA_API_KEY": EXA_KEY, "SEW_FIRECRAWL_API_KEY": "fixture-key"}
        ),
    )
    plan = plan_for(keyed, firecrawl_tools=_tools())
    assert not [
        row for row in plan.view["known_blocked"] if row["arm"] == "firecrawl.structured"
    ]
    assert ("metrics", bench.RECIPE_ARM) not in _blocked(plan)


def test_a_panel_without_firecrawl_accounts_has_no_tool_block(inputs):
    # Firecrawl's structured arm serves LinkedIn and X only: its steps are unused,
    # not blocked, for a YouTube and Bluesky panel.
    assert ("metrics", "firecrawl.structured") not in _blocked(plan_for(inputs))


def test_the_plan_names_missing_credentials_and_unpinned_shapes(inputs, unpinned):
    blocked = _blocked(plan_for(inputs))
    # The inputs configure an Exa key only.
    assert blocked["discovery", "brave.search"]["reason"] == "missing_credential"
    assert blocked["discovery", "parallel.task"]["reason"] == "credential_unavailable"
    assert ("discovery", "exa.search") not in blocked
    # A missing pin is reported ahead of a missing key.
    assert blocked["discovery", unpinned]["reason"] == "billing_shape_unpinned"
    assert all(bench.valid_step_reason(row["reason"]) for row in blocked.values()
               if row["reason"] != "recipe_steps_blocked")


def test_dry_run_never_resolves_or_flags_configured_vault_references(inputs, monkeypatch):
    study, directory, seed, _ = inputs
    reference = "op://" + "/".join(("vault", "item", "field"))
    resolver = CredentialResolver(environ={"SEW_EXA_API_KEY_REF": reference})
    monkeypatch.setattr(
        CredentialResolver, "resolve", lambda *_: pytest.fail("dry run resolved a key")
    )
    blocked = _blocked(plan_for((study, directory, seed, resolver)))
    assert ("discovery", "exa.search") not in blocked
    assert ("discovery", "recipe.default") not in blocked
    assert blocked["discovery", "brave.search"]["reason"] == "missing_credential"


def test_dry_run_lists_brave_blocked_by_a_governed_lease(inputs, monkeypatch):
    resolver = CredentialResolver(
        environ={"SEW_MODE": "agent-os", "SEW_BRAVE_CREDENTIAL_LEASE": "fixture-brave"}
    )
    assert resolver.locally_available("brave", allow_unresolved=True)
    assert (
        "brave"
        not in bench.credentials_for(resolver, plan_for(inputs).profiles).credentials
    )
    monkeypatch.setattr(
        CredentialResolver, "resolve", lambda *_: pytest.fail("dry run resolved a key")
    )
    blocked = _blocked(plan_for((*inputs[:3], resolver)))
    assert blocked["discovery", "brave.search"]["reason"] == "missing_credential"


def test_dry_run_prints_the_known_blocked_cells(inputs, monkeypatch, capsys):
    study, directory, seed, _ = _with_x_accounts(inputs)
    monkeypatch.setattr("sew.persona.catalog.load_set", lambda _: study)
    args = [
        "persona", "run", "--set", study.set_id, "--run-dir", str(directory),
        "--max-usd", "20", "--extractor-model", MODEL, "--recipe", str(seed),
        "--dry-run",
    ]
    assert cli.main(args) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["known_blocked_cells"] == sum(r["cells"] for r in output["known_blocked"])
    assert {
        (row["task"], row["arm"], row["reason"]) for row in output["known_blocked"]
    } >= {("metrics", "firecrawl.structured", "tool_not_approved")}


def test_truth_resumes_a_transient_read_once_and_keeps_other_checkpoints(
    inputs, monkeypatch
):
    study, directory, _, resolver = inputs
    directory.mkdir()
    creator = study.panel[0]
    transient = "https://example.org/transient"
    permanent = "https://example.org/permanent"
    interrupted = "https://example.org/interrupted"
    panel = (
        replace(
            creator,
            accounts=(
                replace(creator.accounts[0], public_url=transient),
                PublicAccount("newsletter", "same-page", public_url=transient),
                PublicAccount("newsletter", "permanent", public_url=permanent),
                PublicAccount("newsletter", "interrupted", public_url=interrupted),
            ),
        ),
    )
    study = replace(study, panel=panel)
    day = DAY.isoformat()
    checkpoint = directory / "public-pages.json"
    bench.atomic_write_json(
        checkpoint,
        {
            "set_id": study.set_id,
            "as_of": day,
            "pages": {permanent: None, interrupted: None},
            "failures": {permanent: {"reason": "tls_error"}},
        },
    )
    monkeypatch.setattr(capture, "_utc_day", lambda: day)
    monkeypatch.setattr(
        capture,
        "read_with_retries",
        lambda *args, **kwargs: public_page.read_with_retries(
            *args, **kwargs, delays=()
        ),
    )
    credentials = bench.credentials_for(resolver, {})
    seen = []

    def read(url):
        seen.append(url)
        if len(seen) == 1:
            return public_page.PageFailure("connection_failed")
        return public_page.PageSnapshot("a" * 64, 42, 42)

    assert capture._public_values(study, directory, day, read, credentials) == []
    assert (
        bench.read_json(checkpoint)["failures"][transient]["reason"]
        == "connection_failed"
    )
    rows = capture._public_values(study, directory, day, read, credentials)
    assert seen == [transient, transient]
    assert [row.value for row in rows] == [42, 42]
    assert bench.read_json(checkpoint)["failures"] == {
        permanent: {"reason": "tls_error"}
    }


@pytest.mark.parametrize("judge_deadline", [1.0, 5.0])
def test_a_timed_out_broker_worker_leaves_time_to_retry(
    tmp_path, monkeypatch, judge_deadline
):
    now = 0.0
    attempts = []

    def advance(seconds):
        nonlocal now
        now += seconds

    def read_worker(command, request, environ, deadline):
        attempts.append(deadline)
        if len(attempts) == 1:
            advance(deadline - now)
            raise subprocess.TimeoutExpired("broker credential request", deadline)
        return json.dumps(
            {
                "receipt": {
                    "env": {"ANTHROPIC_AUTH_TOKEN": "fixture-token"},
                    "fingerprint": "fixture",
                    "expires_at": "2026-12-07T12:00:00Z",
                }
            }
        ).encode()

    clock = SimpleNamespace(monotonic=lambda: now, sleep=advance)
    monkeypatch.setattr(judge_transport, "time", clock)
    monkeypatch.setattr(broker_auth, "time", clock)
    monkeypatch.setattr(broker_auth, "_read_broker_worker", read_worker)
    judge = judge_transport.HarnessJudgeTransport()
    auth = judge._broker_call(
        lambda limit: broker_auth.claude_code_env(tmp_path, timeout_seconds=limit),
        deadline=judge_deadline,
    )
    assert auth["ANTHROPIC_AUTH_TOKEN"] == "fixture-token"
    assert len(attempts) == 2
    assert 0 < attempts[0] < now < attempts[1] < judge_deadline


@pytest.mark.parametrize("auth,provider", [("account", "claude-code"), ("broker", "unknown")])
def test_persona_plan_validates_explicit_claude_provider(inputs, auth, provider):
    with pytest.raises(PersonaError, match="broker auth and a valid provider"):
        plan_for(inputs, **{**HARNESS_FLAGS, "harness_auth": auth, "claude_broker_provider": provider})


@pytest.mark.usefixtures("agent_os_host")
def test_mixed_harnesses_send_the_explicit_provider_only_to_claude():
    args = SimpleNamespace(
        harness_auth="broker", claude_broker_provider="claude-code-corp",
        extractor_harness="codex", judge_harness="claude-code", judge_timeout_seconds=60,
    )
    extractor, judge = cli._topic_model_factories(args, "codex-model", "claude-model")
    assert extractor().claude_broker_provider is None
    assert judge().claude_broker_provider == "claude-code-corp"


def test_a_standalone_plan_reports_a_vault_only_credential_as_blocked(inputs):
    study, directory, seed, _ = inputs
    resolver = CredentialResolver(environ={
        "SEW_MODE": "standalone",
        "SEW_EXA_API_KEY_REF": "op://" + "/".join(("fixture", "Exa", "key")),
    })
    assert not resolver.locally_available("exa", allow_unresolved=True)
    plan = bench.plan_run(
        study, directory, recipe_path=seed, resolver=resolver,
        extractor_model=MODEL, max_usd=20,
    )
    assert any(row["arm"] == "exa.search" and row["reason"] == "missing_credential"
               for row in plan.view["known_blocked"])


def test_search_connection_failure_is_a_transport_error(inputs):
    class Offline:
        def request(self, *args, **kwargs):
            raise ConnectionRefusedError("private detail")

    result = _search_cell(inputs, Offline(), None)
    assert result["steps"][0]["error_class"] == "TransportError"
    assert "private detail" not in json.dumps(result)


def test_persona_writer_records_shared_configuration_read_failure(inputs, monkeypatch):
    plan = plan_for(inputs)
    credentials = bench.credentials_for(inputs[3], plan.profiles)
    cell = next(cell for cell in plan.cells if cell.task == "discovery")
    query = bench._task_request(plan, cell, credentials)
    profiles = [profile for profile in plan.profiles.values() if profile.needs_writer]
    assert profiles

    def fail(*args):
        raise PermissionError("synthetic private path")

    monkeypatch.setattr(bench.profiles, "load_shared", fail)
    written, failure = bench.write_queries_for(
        query, profiles, lambda _: pytest.fail("writer invoked"), credentials, plan.optouts,
    )
    assert written is None and failure.reason == "query_writer_error"
    assert failure.detail["error_class"] == "PermissionError"


@pytest.mark.parametrize("reason", ["response_not_json", "response_not_object"])
def test_harness_invalid_extractor_reply_retries_with_shape_diagnostics(inputs, reason):
    attempts = []

    def reply(payload, *, before_dispatch):
        before_dispatch()
        attempts.append(payload)
        raise JudgeTransportError(reason)

    result = _search_cell(inputs, BenchTransport(), billing.HarnessModel(reply, "claude-code", MODEL))
    assert len(attempts) == 2
    assert result["steps"][0]["reply_shapes"] == [{"type": reason.removeprefix("response_")}] * 2


def test_known_unsent_paid_judge_request_releases_its_reservation(inputs):
    _, directory, _, _ = inputs
    ledger = StudyLedger(directory, max_usd="0.02")
    meter = billing.Meter(ledger, "judge", None, DAY, grading_call="fixture")

    class Offline:
        def request(self, *args, **kwargs):
            raise ConnectionRefusedError("fixture")

    model = billing.JsonModel(MODEL, Offline(), SimpleNamespace(resolve=lambda _: ("fixture", "env")))
    with pytest.raises(PersonaError, match="request failed"):
        model.ask({"instructions": "fixture"}, meter)
    assert ledger.total() == 0
    assert ledger.reservation_balances([meter.attempt])[meter.attempt] == (Decimal(0), True)


def test_signed_out_subscription_stops_queued_tasks_and_other_workers(inputs, monkeypatch):
    from threading import Event
    from time import monotonic, sleep

    plan = plan_for(inputs, **HARNESS_FLAGS, workers=2)
    first, second, *_ = plan.cells
    second_running = Event()
    started = []

    def task(_plan, cell, *args, check_stopped):
        started.append(cell.id)
        if cell == first:
            assert second_running.wait(timeout=3)
            raise billing.SubscriptionLoginError("subscription_login_required")
        assert cell == second
        second_running.set()
        deadline = monotonic() + 3
        while monotonic() < deadline:
            check_stopped()
            sleep(0.001)
        pytest.fail("running worker never received the stop signal")

    monkeypatch.setattr(bench, "_run_task", task)
    with pytest.raises(billing.SubscriptionLoginError, match="subscription_login_required"):
        bench.run(
            plan, approved=plan.pin, transport=BenchTransport(), resolver=inputs[3],
            harness_transport=_harness_factory([], []),
        )
    assert set(started) == {first.id, second.id}
