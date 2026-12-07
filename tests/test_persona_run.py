from copy import deepcopy
from dataclasses import replace
from datetime import date
from decimal import Decimal
import json
from pathlib import Path

import pytest
from conftest import FakeModel, Transport

from sew import cli
from sew.catalog import module_root
from sew.persona import billing, run as bench
from sew.persona.arms import evidence
from sew.persona.catalog import load_study_set
from sew.persona.importer import import_arm
from sew.persona.policy import PersonaError
from sew.persona.spend import StudyLedger
from sew.providers import CredentialResolver, HttpResponse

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
            return HttpResponse(200, {"costDollars": {"total": 0.001}, "results": []})
        pytest.fail(f"unexpected offline request to {url}")


class BenchModel(FakeModel):
    model_id = MODEL

    def ask(self, payload, meter):
        meter.reserve("model", "0.002")
        meter.record_charge(billing.Cost(Decimal("0.001"), None, "measured"))
        self.seen.append(payload)
        if payload["instructions"] == evidence.EXTRACT:
            return {
                "claims": [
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
        extractor_model=MODEL,
        resolver=resolver,
        **{"max_usd": "20", **kw},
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
    assert output["cells"] == 55
    assert output["estimated_source_eligibility"] == {
        "planned_metric_fields": 10,
        "first_party_percent": 20,
        "public_page_percent": 0,
    }
    assert output["measured_leave_one_out_consensus_coverage"] == "pending grading"
    assert "perplexity.sonar" in output["unverified_profile_fields"]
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
    assert outcome["cells_by_status"] == {"resumed": 55}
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
