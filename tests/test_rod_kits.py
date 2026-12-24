import json
import socket
from copy import deepcopy
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest
from conftest import KEYS, Transport
from jsonschema import Draft202012Validator

from sew.cli import main
from sew.insight.catalog import load_profiles, load_shared, placeholders, request_body
from sew.insight.run import Ledger
from sew.providers import CredentialResolver
from sew.rod import credentials as rod_credentials
from sew.rod.deployment import Deployment, load_deployment
from sew.rod.kits import DILIGENCE_LIMITS, kit_validator, validate_kit
from sew.rod.options import catalog, evaluate
from sew.rod.planner import plan
from sew.rod.request import Budget, Request, RodError
from sew.topic.artifacts import sha256
from sew.topic.catalog import TopicError, parse_topic
from sew.topic.refresh import plan_topic_refresh
from sew.topic.run import execute_topic_run, plan_topic_run


@pytest.fixture(scope="module")
def deployment():
    return Deployment()


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def unexpected_socket(*args, **kwargs):
        pytest.fail("A test tried to open a socket.")

    monkeypatch.setattr(socket, "socket", unexpected_socket)
    monkeypatch.setattr(socket, "create_connection", unexpected_socket)
    monkeypatch.setenv("SEW_MODE", "standalone")
    monkeypatch.delenv("SEW_ROD_OVERLAY", raising=False)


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


def request_for(deployment, kit_id, level, **kwargs):
    kit = deployment.kits[kit_id].document
    setups = tuple(kit["defaults"][level])
    routes = tuple(dict.fromkeys(deployment.setups[setup].route for setup in setups))
    return replace(
        Request(
            kit_id,
            routes,
            setups,
            level,
            "standard",
            "host",
            Budget(15),
            questions=("Which public sources cover this question?",),
            kit_fields={"jurisdiction": "EU", "as_of": "2026-04-01"}
            if kit_id == "legal"
            else {},
            sharing=kit["default_sharing"],
        ),
        **kwargs,
    )


def test_kit_schema_and_catalog(deployment, capsys):
    Draft202012Validator.check_schema(kit_validator().schema)
    assert main(["rod", "kits"]) == 0
    assert {line.split()[0] for line in capsys.readouterr().out.splitlines()} == {
        "gtm",
        "legal",
        "practitioner",
        "technical",
        "general",
    }
    assert main(["rod", "kits", "--json"]) == 0
    listing = json.loads(capsys.readouterr().out)
    assert listing == catalog(deployment)["kits"]
    assert listing["legal"]["report_template"]["required_fields"] == [
        "jurisdiction",
        "as_of",
    ]
    assert listing["legal"]["report_template"]["every_page"] is True
    assert "not legal advice" in listing["legal"]["report_template"]["disclaimers"][0]
    assert all(not row["recommendations"] for row in listing.values())


@pytest.mark.parametrize(
    "failure", ["result", "pin", "route", "default", "template", "id", "freshness"]
)
def test_kit_rejects_invalid_data(deployment, failure):
    doc = deepcopy(deployment.kits["legal"].document)
    if failure == "result":
        doc["study_results"] = []
    elif failure == "pin":
        doc["routes"]["search_writer"]["data_sources"]["primary_law"]["sha256"] = (
            "a" * 64
        )
    elif failure == "route":
        doc["routes"]["agent"]["setups"].append("brave.search")
    elif failure == "default":
        doc["defaults"]["verified"] = ["brave.search"]
    elif failure == "template":
        doc["report_template"]["every_page"] = False
    elif failure == "freshness":
        doc["source_freshness_days"] = 0
    else:
        doc["id"] = "general"
    with pytest.raises(RodError, match="kit|Kit"):
        validate_kit(doc, "legal", deployment.setups)


@pytest.mark.parametrize(
    "fields, reason",
    [
        ({}, "jurisdiction"),
        ({"jurisdiction": " "}, "jurisdiction"),
        ({"jurisdiction": "EU"}, "as-of date"),
        ({"jurisdiction": "EU", "as_of": "2026-02-30"}, "as-of date"),
        ({"jurisdiction": "EU", "as_of": "20260401"}, "as-of date"),
        ({"jurisdiction": "EU", "as_of": "2026-04-01", "region": "EU"}, "not offered"),
    ],
)
def test_legal_intake_fields_are_checked_by_evaluate_and_plan(
    deployment, fields, reason
):
    request = request_for(deployment, "legal", "quick", kit_fields=fields)
    assert reason in evaluate(request, deployment)["reason"]
    with pytest.raises(RodError, match=reason):
        plan(request, deployment)


def test_every_kit_default_passes_evaluate_in_team_and_public(deployment):
    for kit in deployment.kits:
        for level in DILIGENCE_LIMITS:
            request = request_for(deployment, kit, level)
            assert evaluate(request, replace(deployment, team_mode=True))["available"]
            public = evaluate(
                replace(request, keys="byok"), replace(deployment, profile="public")
            )
            assert public["available"], (kit, level, public["reasons"])
            if level == "verified":
                published = evaluate(
                    replace(request, publication_grade=True), deployment
                )
                assert published["available"], (kit, published["reasons"])


@pytest.mark.parametrize("level", ["cited", "verified"])
def test_legal_parallel_request_has_no_rolling_publication_cutoff(deployment, level):
    document = plan(request_for(deployment, "legal", level), deployment)
    question = document["frozen_set"]["questions"][0]
    profile = deployment.setups["parallel.research.pro"].profile
    shared = load_shared()
    run_date = date(2026, 12, 22)
    body = request_body(
        profile, question, placeholders(question, profile, shared, run_date)
    )
    assert question["freshness_days"] is None
    assert "Only use sources published" not in body["input"]
    assert "2025-12-22" not in body["input"]
    general = plan(request_for(deployment, "general", "quick"), deployment)
    assert general["frozen_set"]["questions"][0]["freshness_days"] == 365


def test_domain_profiles_are_opt_in_pinned_and_use_sourced_prices(deployment):
    defaults = load_profiles()
    data_sources = {
        row["profile"]: row["sha256"]
        for kit in deployment.kits.values()
        for route in kit.document["routes"].values()
        for row in route["data_sources"].values()
    }
    assert set(data_sources) == set(deployment.prices.search_profiles)
    assert set(data_sources).isdisjoint(defaults)
    inventory = catalog(deployment)["setups"]
    for key, digest in data_sources.items():
        assert inventory[key]["profile_digest"] == digest
        price = deployment.prices.search_profiles[key]
        assert price["source"].startswith("https://") and price["as_of"]
    assert inventory["exa.search.government"]["collection_high_usd"] == pytest.approx(
        0.017
    )
    assert inventory["firecrawl.search.developer"][
        "collection_high_usd"
    ] == pytest.approx(0.010)
    profile = deployment.setups["firecrawl.search.developer"].profile
    question = {"id": "docs", "text": "Current documentation", "freshness_days": 30}
    values = placeholders(question, profile, load_shared(), date(2026, 12, 22))
    assert request_body(profile, question, values)["tbs"] == (
        "cdr:1,cd_min:11/22/2026,cd_max:12/22/2026"
    )
    for kit, setup in (
        ("gtm", "exa.search.company"),
        ("gtm", "exa.search.people"),
        ("technical", "exa.search.papers"),
    ):
        request = request_for(
            deployment, kit, "quick", setups=(setup,), routes=("search_writer",)
        )
        estimate = plan(request, deployment)["estimate"]
        assert estimate["unpriced_setups"] == [setup]
        assert estimate["high_usd"] is None
        assert estimate["known_high_usd"] > 0
    general = request_for(
        deployment,
        "general",
        "quick",
        setups=("exa.search.company",),
        routes=("search_writer",),
    )
    assert "not offered" in evaluate(general, deployment)["reason"]


@pytest.mark.parametrize("kit", ["technical", "practitioner"])
def test_papers_index_uses_publication_category(deployment, kit):
    request = request_for(
        deployment, kit, "quick", setups=("exa.search.papers",), routes=("search_writer",)
    )
    assert evaluate(request, deployment)["available"]
    assert deployment.setups["exa.search.papers"].profile.params["category"] == "publication"


def write_overlay(tmp_path):
    path = tmp_path / "overlay.json"
    path.write_text(
        json.dumps(
            {
                "schema": "rod-overlay/v1",
                "recommendations": {
                    "legal": ["parallel.research.pro", "exa.search.government"]
                },
                "cost_priors": {
                    "search_writer": {
                        "report_writer": {"low": [100, 10], "high": [200, 20]}
                    }
                },
            }
        )
    )
    return path


def test_overlay_merges_at_start_and_digest_reaches_the_run_manifest(
    deployment, tmp_path, capsys
):
    path = write_overlay(tmp_path)
    data = path.read_bytes()
    configured = load_deployment({"SEW_ROD_OVERLAY": str(path)})
    assert catalog(configured)["kits"]["legal"]["recommendations"] == [
        "parallel.research.pro",
        "exa.search.government",
    ]
    assert configured.kits == deployment.kits
    path.unlink()
    request = request_for(deployment, "legal", "quick")
    document = plan(request, configured)
    assert (
        document["estimate"]["high_usd"]
        < plan(request, deployment)["estimate"]["high_usd"]
    )
    assert document["manifest_fields"] == {"overlay_digest": sha256(data)}
    assert str(path) not in json.dumps(document)
    assert document["report_template"]["every_page"]
    topic = parse_topic(document["topic_yaml"])
    assert "eur-lex.europa.eu" in topic.sources.prefer
    assert request.kit_fields["as_of"] in topic.context
    topic_path = tmp_path / f"{document['frozen_set']['set_id']}.yaml"
    topic_path.write_text(document["topic_yaml"])
    topic_path.with_suffix(".set.json").write_text(json.dumps(document["frozen_set"]))
    run_args = {
        "extractor_model": configured.writer.model,
        "state_root": tmp_path / "state",
    }
    cli_args = [
        "topic", "run", "--topic", str(topic_path),
        "--state-root", str(run_args["state_root"]),
        "--extractor-model", run_args["extractor_model"],
    ]
    overlay_digest = document["manifest_fields"]["overlay_digest"]
    assert main([*cli_args, "--dry-run", "--overlay-digest", overlay_digest]) == 0
    assert json.loads(capsys.readouterr().out)["overlay_digest"] == sha256(data)
    prepared = plan_topic_run(topic_path, **run_args, **document["manifest_fields"])
    transport = Transport()
    execute_topic_run(
        prepared,
        transport=transport,
        resolver=CredentialResolver(environ=KEYS),
        progress=None,
        sleep=lambda _: None,
    )
    assert len(transport.calls) == 1
    query = transport.calls[0][3]
    assert "eur-lex.europa.eu" in query["includeDomains"]
    run_dir = Path(prepared["run_dir"])
    manifest = json.loads((run_dir / "manifest.json").read_text())
    assert manifest["overlay_digest"] == sha256(data)
    assert "cost_priors" not in manifest and "recommendations" not in manifest
    plan_topic_run(
        topic_path, **run_args, run_id=manifest["run_id"], **document["manifest_fields"]
    )
    with pytest.raises(TopicError, match=f"--run {manifest['run_id']}.*original --overlay-digest"):
        plan_topic_run(topic_path, **run_args)
    resume_args = [*cli_args, "--run", manifest["run_id"]]
    assert main([*resume_args, "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["overlay_digest"] == sha256(data)
    ledger = Ledger(
        run_dir / "ledger.json",
        max_usd=prepared["max_usd"],
        arm_caps=prepared["arm_caps_usd"],
        persist_reservations=True,
        private=True,
    )
    arm = "exa.search.government"
    assert ledger.reserve(arm, 0.017)
    assert main([*resume_args, "--release-confirmed-hold", f"{arm}=0.017"]) == 0
    assert json.loads(capsys.readouterr().out)["held_usd"] == 0
    refreshed = plan_topic_refresh(run_dir, all_questions=True)
    assert refreshed["identity"]["overlay_digest"] == sha256(data)
    with pytest.raises(TopicError, match="different overlay_digest"):
        plan_topic_run(
            topic_path,
            **run_args,
            run_id=manifest["run_id"],
            overlay_digest="sha256:" + "0" * 64,
        )


@pytest.mark.parametrize("gitfile", [False, True])
def test_overlay_refuses_checkout_paths_before_parsing(tmp_path, gitfile):
    outside = write_overlay(tmp_path)
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    marker = checkout / ".git"
    if gitfile:
        marker.write_text("gitdir: ../git-metadata\n")
    else:
        marker.mkdir()
    inside = checkout / "inside.json"
    inside.write_text("invalid JSON")
    inward = tmp_path / "inward.json"
    inward.symlink_to(inside)
    outward = checkout / "outward.json"
    outward.symlink_to(outside)
    for path in (inside, inward, outward):
        with pytest.raises(RodError, match="outside git checkouts") as error:
            load_deployment({"SEW_ROD_OVERLAY": str(path)})
        assert str(path) not in str(error.value)


@pytest.mark.parametrize(
    "update",
    [
        {"recommendations": {"general": ["exa.search.company"]}},
        {"cost_priors": {"agent": {"low": [200, 10], "high": [100, 20]}}},
        {"cost_priors": {"endpoint": {"low": [0, True], "high": [100, 20]}}},
        {"unexpected": "private fixture text"},
    ],
)
def test_invalid_overlay_is_refused_without_echoing_content(tmp_path, update):
    path = tmp_path / "overlay.json"
    path.write_text(json.dumps({"schema": "rod-overlay/v1", **update}))
    with pytest.raises(RodError, match="overlay") as error:
        load_deployment({"SEW_ROD_OVERLAY": str(path)})
    assert "private fixture text" not in str(error.value)
