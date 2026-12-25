import json
import socket
from dataclasses import replace

import pytest
from jsonschema import Draft202012Validator

from sew.cli import main
from sew.insight.catalog import load_set_file
from sew.providers import CredentialResolver
from sew.rod import credentials as rod_credentials
from sew.rod.budget import BudgetContext
from sew.rod.deployment import (
    Attestation,
    Deployment,
    Kit,
    WorkerClass,
    ZdrRule,
    load_deployment,
)
from sew.rod.options import catalog, evaluate
from sew.rod.planner import plan
from sew.rod.request import RodError, load_request, request_validator, validate_request
from sew.topic.catalog import parse_topic


def request_document(**changes):
    return {
        "schema": "rod-request/v1",
        "kit": "general",
        "input": {"questions": ["What does the community standard require?"]},
        "routes": ["endpoint"],
        "setups": ["parallel.research.pro"],
        "diligence": "quick",
        "retention": "standard",
        "keys": "host",
        "budget": {"max_usd": 5},
        **changes,
    }


@pytest.fixture(scope="module")
def deployment():
    return Deployment()


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def unexpected_socket(*args, **kwargs):
        pytest.fail("Planning or catalog attempted to open a socket")

    monkeypatch.setattr(socket, "socket", unexpected_socket)
    monkeypatch.setattr(socket, "create_connection", unexpected_socket)
    monkeypatch.setenv("SEW_MODE", "standalone")


@pytest.fixture(autouse=True)
def no_host_keys(monkeypatch, tmp_path):
    """Host-key routes find no key, as on an offline runner; patch one to supply it."""
    absent = tmp_path / "no-host-keys"
    empty = {
        "SEW_CONFIG": str(absent / "sew.yaml"),
        "SEW_ENV_FILE": str(absent / ".env"),
    }

    class NoHostKeys(CredentialResolver):
        def __init__(self, *, environ=None, **kwargs):
            super().__init__(environ=empty if environ is None else environ, **kwargs)

    monkeypatch.setattr(rod_credentials, "CredentialResolver", NoHostKeys)


def test_schema_round_trip(tmp_path):
    schema = request_validator().schema
    Draft202012Validator.check_schema(schema)
    document = request_document(
        keys="byok", zdr_self_attested=["parallel"], never_send=["reserved term"]
    )
    path = tmp_path / "request.json"
    path.write_text(json.dumps(document))
    loaded = load_request(path)
    assert loaded.questions == tuple(document["input"]["questions"])
    assert loaded.sharing == "private"
    assert validate_request(loaded.to_dict()) == loaded
    assert request_validator().is_valid(loaded.to_dict())


@pytest.mark.parametrize(
    "changes",
    [
        {"acknowledged_no_retention": True},
        {"acknowledged_non_reproducible": True},
        {"zdr_self_attested": ["parallel"]},
        {"api_keys": {"parallel": "dummy"}},
        {"input": {"topic_draft": "draft", "questions": ["A question?"]}},
        {"input": {"topic_draft": "../draft"}},
        {"input": {"topic_draft": "draft\n"}},
        {"input": {"questions": []}},
        {"input": {"questions": ["Question?"] * 11}},
        {"input": {"questions": [" "]}},
        {"budget": {"max_usd": float("inf")}},
        {"budget": {"max_usd": 0, "max_model_calls": 1.5}},
    ],
)
def test_schema_refusals(changes):
    with pytest.raises(RodError, match="Invalid|finite"):
        validate_request(request_document(**changes))


def test_explicit_questions_compile_to_real_trp_documents(
    deployment, tmp_path, monkeypatch
):
    from sew.rod import drafts

    def unexpected_call(*args, **kwargs):
        pytest.fail("Explicit questions attempted expansion")

    monkeypatch.setattr(drafts, "single_expansion", unexpected_call)
    request = validate_request(request_document())
    document = plan(request, deployment)
    assert not list(tmp_path.iterdir())
    topic = parse_topic(document["topic_yaml"])
    frozen = document["frozen_set"]
    assert topic.arms == request.setups
    assert topic.questions[0].text == request.questions[0]
    assert frozen["expansion_digest"] is None
    path = tmp_path / f"{frozen['set_id']}.set.json"
    loaded = load_set_file(path, data=json.dumps(frozen).encode())
    assert loaded.questions[0]["id"] == document["cells"][0]["question_id"]
    assert document["steps"] == [{"id": "collect", "count": 1}]
    assert document["estimate"]["high_usd"] == pytest.approx(0.10)


def test_diligence_steps_and_caps(deployment):
    search = {"routes": ["search_writer"], "setups": ["brave.search"]}
    quick = plan(validate_request(request_document(**search)), deployment)
    cited = plan(
        validate_request(request_document(**search, diligence="cited")), deployment
    )
    assert [(row["id"], row.get("implementation")) for row in quick["steps"]] == [
        ("query_writer", "sew.insight.queries.write_queries"),
        ("collect", None),
        ("report_writer", "sew.insight.rubric_reports.writer_payload"),
    ]
    assert [step["id"] for step in cited["steps"]][-2:] == ["brief", "citation_support"]
    assert cited["steps"][-1]["provider"] != cited["steps"][-2]["provider"]
    verified = validate_request(
        request_document(
            routes=["search_writer", "endpoint"],
            setups=["brave.search", "parallel.research.pro"],
            diligence="verified",
            publication_grade=True,
            budget={"max_usd": 50, "max_model_calls": 400, "deadline_minutes": 10},
        )
    )
    published = plan(verified, replace(deployment, reference_tier=deployment.writer))
    ids = [step["id"] for step in published["steps"]]
    assert ids[-6:] == [
        "rubric_primary",
        "rubric_agreement",
        "reference_tier_spot_check",
        "frozen_pin_manifest",
        "evidence_pack",
        "cost_receipt",
    ]
    assert {
        "extract",
        "cluster",
        "page_verify",
        "agreement_conflict_source_grade",
        "brief",
    } <= set(ids)
    assert published["caps"] == {
        "max_usd": 50,
        "max_model_calls": 400,
        "deadline_minutes": 10,
    }
    retained = plan(replace(verified, retention="no_capture"), deployment)
    assert "evidence_pack" not in {step["id"] for step in retained["steps"]}
    assert (
        retained["compatibility"]["publication_grade"]["grade_card"]
        == "graded, not reproducible"
    )


@pytest.mark.parametrize(
    "context, match",
    [
        (BudgetContext(4, 10), "per-run cap"),
        (BudgetContext(10, 4), "remaining monthly budget"),
    ],
)
def test_budget_context_refuses_cap_even_if_estimate_fits(deployment, context, match):
    request = validate_request(request_document())
    assert evaluate(request, deployment)["budget"]["available"]
    assert plan(request, deployment)["caps"]["max_usd"] == 5
    result = evaluate(request, deployment, context)
    assert not result["budget"]["available"]
    assert match in result["budget"]["reason"]
    with pytest.raises(RodError, match=match):
        plan(request, deployment, context)
    assert plan(request, deployment, BudgetContext(5, 5))["caps"]["max_usd"] == 5


def test_estimate_must_fit_request_cap(deployment):
    request = validate_request(request_document(budget={"max_usd": 0.05}))
    assert "estimated cost" in evaluate(request, deployment)["budget"]["reason"]
    with pytest.raises(RodError, match="estimated cost"):
        plan(request, deployment)


def test_unpriced_is_never_zero(deployment):
    request = validate_request(request_document(setups=["exa.research.auto"]))
    result = plan(request, deployment)["estimate"]
    assert result["unpriced_setups"] == ["exa.research.auto"]
    assert result["low_usd"] is None and result["high_usd"] is None
    assert result["collection_by_setup"]["exa.research.auto"] == {
        "low_usd": None,
        "high_usd": None,
    }


@pytest.mark.parametrize("retention", ["no_capture", "zdr"])
def test_nonstandard_requires_private_sharing(deployment, retention):
    request = validate_request(request_document(retention=retention, sharing="team"))
    result = evaluate(request, deployment)
    assert not result["available"]
    assert result["sharing"]["team"] == {
        "available": False,
        "reason": "Only standard runs can be shared with the team.",
    }
    assert result["sharing"]["private"]["available"]


def test_account_attestations_are_scoped_to_paying_credentials(deployment):
    deployment = replace(
        deployment,
        zdr={("parallel", None): ZdrRule("account_attested")},
        host_accounts={"parallel-web": "paying"},
        attestations=(Attestation("parallel", "paying", "admin", "2026-01-01"),),
    )
    request = validate_request(request_document(retention="zdr"))
    setup = request.setups[0]
    result = evaluate(request, deployment)
    assert result["available"]
    assert result["setups"][setup]["zdr"]["label"] == "admin-attested team account"
    result = evaluate(replace(request, keys="byok"), deployment)
    assert (
        not result["available"]
        and "Your key needs" in result["setups"][setup]["reason"]
    )
    byok = replace(request, keys="byok", zdr_self_attested=("parallel",))
    assert (
        evaluate(byok, deployment)["setups"][setup]["zdr"]["label"]
        == "self-attested by the user"
    )
    disabled = evaluate(byok, replace(deployment, byok_self_attestation=False))
    assert (
        not disabled["available"]
        and "disables BYOK" in disabled["setups"][setup]["reason"]
    )
    for row in (
        Attestation("parallel", "other"),
        Attestation("parallel", "paying", revoked=True),
    ):
        refused = evaluate(request, replace(deployment, attestations=(row,)))
        assert (
            not refused["available"]
            and "paying host account" in refused["setups"][setup]["reason"]
        )


def test_zdr_routes_and_model_dependencies(deployment):
    baseline = validate_request(request_document(retention="zdr"))
    assert "paying host account" in evaluate(baseline, deployment)["reason"]
    assert "no ZDR basis" in evaluate(baseline, replace(deployment, zdr={}))["reason"]
    registry = {
        ("firecrawl", None): ZdrRule("per_request"),
        ("firecrawl", "research"): ZdrRule("unavailable"),
        ("parallel", "research"): ZdrRule("verified_header"),
        ("parallel", "search.advanced"): ZdrRule("default_endpoint"),
    }
    deployment = replace(deployment, zdr=registry)
    assert (
        evaluate(baseline, deployment)["setups"][baseline.setups[0]]["zdr"]["label"]
        == "verified header"
    )
    fire = replace(baseline, setups=("firecrawl.research",))
    assert "no ZDR basis" in evaluate(fire, deployment)["reason"]
    search = replace(baseline, setups=("parallel.search",), routes=("search_writer",))
    assert not evaluate(search, deployment)[
        "available"
    ]  # Extract needs its own route basis.
    registry[("parallel", "extract.advanced")] = ZdrRule("default_endpoint")
    assert "Search writer requires openai" in evaluate(search, deployment)["reason"]
    registry.update(
        {
            ("openai", None): ZdrRule("account_attested"),
            ("anthropic", None): ZdrRule("account_attested"),
        }
    )
    byok = replace(search, keys="byok", zdr_self_attested=("openai", "anthropic"))
    row = evaluate(byok, deployment)["setups"]["parallel.search"]
    assert row["available"] and row["zdr"]["label"] == "default ZDR endpoint"
    fire_search = replace(byok, setups=("firecrawl.search",))
    assert (
        evaluate(fire_search, deployment)["setups"]["firecrawl.search"]["zdr"]["label"]
        == "per-request control"
    )


def test_agents_public_team_and_retention(deployment):
    request = validate_request(
        request_document(routes=["agent"], setups=["codex-native.search"])
    )
    assert evaluate(request, deployment)["available"]
    local_team = replace(deployment, team_mode=True)
    assert "pool unit" in evaluate(request, local_team)["reason"]
    team = replace(local_team, kernel="host")
    reason = evaluate(request, team)["reason"]
    assert reason == "Team mode needs an agent worker class for openai."
    pooled = replace(
        team, worker_classes={"agent": (WorkerClass("fixture-agent", "openai"),)}
    )
    assert evaluate(request, pooled)["available"]
    for candidate in (deployment, pooled):
        result = evaluate(replace(request, retention="no_capture"), candidate)
        assert result["kernel"] == "local"
        assert "stores content" in result["reason"]
    public = evaluate(
        replace(request, keys="byok"), replace(deployment, profile="public")
    )
    assert (
        not public["available"]
        and "public profile" in public["routes"]["agent"]["reason"]
    )
    assert "requires your own API keys" in public["keys"]["host"]["reason"]
    assert (
        evaluate(
            replace(request, retention="no_capture"),
            replace(deployment, retention_modes=("standard",)),
        )["retention"]["no_capture"]["available"]
        is False
    )


def test_kit_route_and_diligence_reasons(deployment):
    baseline = validate_request(request_document())
    legal = replace(baseline, kit="legal")
    assert "jurisdiction" in evaluate(legal, deployment)["reason"]
    assert (
        "as-of date"
        in evaluate(replace(legal, kit_fields={"jurisdiction": "EU"}), deployment)[
            "reason"
        ]
    )
    assert evaluate(
        replace(legal, kit_fields={"jurisdiction": "EU", "as_of": "2026-04-01"}),
        deployment,
    )["available"]
    assert (
        "research route"
        in evaluate(replace(baseline, routes=("search_writer",)), deployment)["reason"]
    )
    constrained = replace(
        deployment, kits={"general": Kit(frozenset({"parallel.research"}))}
    )
    assert "selected kit" in evaluate(baseline, constrained)["reason"]
    disabled = replace(deployment, disabled_providers=frozenset({"parallel"}))
    assert "provider is disabled" in evaluate(baseline, disabled)["reason"]
    result = evaluate(baseline, deployment)
    assert set(result["setups"]) == set(deployment.setups)
    assert all(row["reason"] for row in result["setups"].values())
    assert "2–4" in result["diligence"]["verified"]["reason"]
    assert "verified diligence" in result["publication_grade"]["reason"]
    two = replace(
        baseline,
        setups=("parallel.research.pro", "exa.research.medium"),
        diligence="verified",
        publication_grade=True,
    )
    assert evaluate(two, deployment)["available"]
    one_vendor = replace(
        deployment,
        judges=(deployment.writer, replace(deployment.writer, model="claude-opus-5-5")),
    )
    assert (
        "different vendors" in evaluate(two, one_vendor)["publication_grade"]["reason"]
    )


def test_catalog_and_plan_cli_are_offline_and_read_config(
    tmp_path, monkeypatch, capsys, deployment
):
    config = tmp_path / "desk.yaml"
    config.write_text("rod:\n  byok_self_attestation: false\n")
    monkeypatch.setenv("SEW_CONFIG", str(config))
    assert not load_deployment().byok_self_attestation
    assert main(["rod", "catalog", "--json"]) == 0
    public = json.loads(capsys.readouterr().out)
    assert public["byok_self_attestation"] is False
    assert set(public["setups"]) == set(catalog(deployment)["setups"])
    assert public["setups"]["grok-native.research"]["priced"] is False
    path = tmp_path / "request.json"
    path.write_text(json.dumps(request_document()))
    before = set(tmp_path.iterdir())
    assert main(["rod", "plan", "--request", str(path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["schema"] == "rod-plan/v1"
    assert set(tmp_path.iterdir()) == before
    assert main(["rod", "plan", "--request", str(path)]) == 0
    assert "No calls made. Nothing written." in capsys.readouterr().out


def test_plan_refuses_call_cap_below_planned_calls(deployment):
    request = validate_request(
        request_document(
            routes=["search_writer"],
            setups=["brave.search"],
            budget={"max_usd": 5, "max_model_calls": 5},
        )
    )
    decision = evaluate(request, deployment)
    assert decision["planned_model_calls"] == 6
    assert not decision["budget"]["available"]
    with pytest.raises(RodError, match="max_model_calls of at least 6"):
        plan(request, deployment)


def test_zero_cap_refuses_unpriced_work(deployment):
    request = validate_request(
        request_document(
            setups=["exa.research.auto"],
            budget={"max_usd": 0},
        )
    )
    assert "unpriced work" in evaluate(request, deployment)["budget"]["reason"]


@pytest.mark.parametrize(
    "setup_id", ["openai-responses.research", "claude-native.research"]
)
def test_model_backed_collection_estimate_respects_profile_floor(deployment, setup_id):
    from sew.rod.estimate import setup_range

    setup = deployment.setups[setup_id]
    _, high = setup_range(setup, deployment.prices)
    assert high >= setup.profile.est_cost_usd
