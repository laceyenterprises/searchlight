import json
import logging
import socket
import sqlite3
import sys
from contextlib import closing
from dataclasses import replace
from functools import partial
from pathlib import Path
from uuid import uuid4

import pytest

from sew.insight import capture
from sew.insight.queries import search_round
from sew.providers import CredentialResolver, HttpResponse
from sew.rod import credentials as rod_credentials
from sew.rod.attestations import AttestationStore
from sew.rod.credentials import CHECKS, RunKeys, check_key, redact
from sew.rod.deployment import Deployment
from sew.rod.estimate import private_collection_upper
from sew.rod.options import evaluate
from sew.rod.request import RodError, validate_request
from sew.rod.retention import PrivateRunStore, Receipt
from sew.rod.runtime import run_private
from sew.rod.transport import (
    ATTESTATION,
    RunTransport,
    TransportError,
    apply_controls,
    profile_targets,
)
from sew.rod.zdr import find_rule
from sew.topic.guards import OutboundGuard

QUESTION = "Which draft standard covers museum lighting?"
NEVER_SEND = "orchid launch phrase"
TOPIC = "indoor lighting task context"
ACKS = {"acknowledged_no_retention": True, "acknowledged_non_reproducible": True}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def no_network(*args, **kwargs):
        pytest.fail("Unexpected network call")

    monkeypatch.setattr(socket, "socket", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)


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


@pytest.fixture
def keys():
    return {provider: uuid4().hex for provider in CHECKS}


@pytest.fixture
def deployment():
    return replace(Deployment(), kernel="host", team_mode=True)


@pytest.fixture
def store(tmp_path):
    result = PrivateRunStore(tmp_path / "desk")
    yield result
    result.close()


class FakeTransport:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.requests = []
        self.headers = []
        self.timeouts = []

    def request(self, method, url, *, headers, json_body, timeout_seconds):
        self.requests.append((method, url, json_body))
        self.headers.append(headers)
        self.timeouts.append(timeout_seconds)
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response


def request(
    setup,
    *,
    retention="zdr",
    key_mode="byok",
    attested=("anthropic", "openai"),
    cap=5,
    kit="general",
):
    return validate_request(
        {
            "schema": "rod-request/v1",
            "kit": kit,
            "retention": retention,
            "keys": key_mode,
            "sharing": "private",
            "diligence": "quick",
            **({"zdr_self_attested": list(attested)} if key_mode == "byok" else {}),
            "routes": ["search_writer" if ".search" in setup else "endpoint"],
            "setups": [setup],
            "never_send": [NEVER_SEND],
            "input": {
                "questions": [QUESTION],
                "kit_fields": {"region": TOPIC} if kit == "gtm" else {},
            },
            "budget": {"max_usd": cap},
        }
    )


def run(request, deployment, store, transport, keys, pipeline):
    return run_private(
        request,
        deployment,
        owner="owner",
        store=store,
        pipeline=pipeline,
        transport=transport,
        byok=keys,
        **ACKS,
    )


def no_pipeline(_):
    pytest.fail("Provider preflight admitted run content")


def assert_no_content(transport):
    recorded = json.dumps(transport.requests)
    for content in (QUESTION, NEVER_SEND, TOPIC):
        assert content not in recorded


def xai_response(header=True):
    return HttpResponse(
        200,
        {
            "output_text": "The published index contains one draft.",
            "usage": {"input_tokens": 8, "output_tokens": 6},
        },
        {"X-Zero-Data-Retention": "true"} if header else {},
    )


def test_xai_header_required_before_and_after_content(deployment, store, keys):
    research = request("xai-grok.research")
    absent = FakeTransport(xai_response(False))
    receipt = run(research, deployment, store, absent, keys, no_pipeline)
    assert receipt.status == "failed" and receipt.reason == "zdr_attestation_required"
    assert len(absent.requests) == 1
    assert_no_content(absent)
    assert receipt.collection_fees[0]["usd"] > 0

    missing_on_content = FakeTransport(xai_response(), xai_response(False))

    def collect(local):
        assert local.kernel == "local"
        return local.collect(
            research.setups[0], local.plan["frozen_set"]["questions"][0]
        )

    receipt = run(research, deployment, store, missing_on_content, keys, collect)
    assert receipt.status == "failed" and receipt.reason == "zdr_attestation_required"
    assert len(missing_on_content.requests) == 2
    assert QUESTION in json.dumps(missing_on_content.requests[1])
    assert missing_on_content.requests[0][2]["store"] is False
    assert missing_on_content.requests[1][2]["store"] is False


@pytest.mark.parametrize(
    "error", [TimeoutError(QUESTION), HttpResponse(403, {"error": "Forbidden"})]
)
def test_firecrawl_general_failure_retries_and_scrape_cannot_admit_search(
    deployment, store, keys, error
):
    fake = FakeTransport(
        HttpResponse(200, {"success": True, "creditsUsed": 2}), error, error
    )
    receipt = run(
        request("firecrawl.search"), deployment, store, fake, keys, no_pipeline
    )
    assert receipt.reason == "zdr_preflight_unavailable"
    assert [url.rsplit("/", 1)[-1] for _, url, _ in fake.requests] == [
        "scrape",
        "search",
        "search",
    ]
    assert fake.requests[0][2]["url"] == "https://example.com/"
    assert fake.requests[0][2]["zeroDataRetention"] is True
    assert fake.requests[1][2] == {
        "query": "example.com",
        "limit": 1,
        "enterprise": ["zdr"],
    }
    assert receipt.collection_fees[0]["usd"] == pytest.approx(0.00166)
    fee = 0.0 if isinstance(error, HttpResponse) else None
    assert [row["usd"] for row in receipt.collection_fees[1:]] == [fee, fee]
    assert receipt.cost_unknown is (fee is None)
    assert receipt.cost_usd == pytest.approx(0.00166)
    assert_no_content(fake)


def test_firecrawl_exact_discriminator_policy_branch(deployment, store, keys):
    # Simulate an entry backed by provider docs. The shipped row has no such
    # discriminator, so a 403 alone can never make this claim.
    registry = dict(deployment.zdr)
    route = ("firecrawl", "search")
    assert registry[route].refusal is None
    registry[route] = replace(
        registry[route],
        refusal=("code", "fixture_zdr_refusal"),
        refusal_source="https://example.com/provider-docs",
    )
    deployment = replace(deployment, zdr=registry)
    fake = FakeTransport(
        HttpResponse(200, {"success": True}),
        HttpResponse(403, {"code": "fixture_zdr_refusal"}),
    )
    receipt = run(
        request("firecrawl.search"), deployment, store, fake, keys, no_pipeline
    )
    assert receipt.reason == "zdr_attestation_required"
    assert str(TransportError(receipt.reason)) == ATTESTATION
    assert len(fake.requests) == 2
    assert_no_content(fake)


def test_probes_consume_run_cap_before_run_content(deployment, store, keys):
    # Simulate a costly scrape probe and an uncertain search probe.
    price = deployment.prices.vendors["firecrawl"]["usd_per_credit"]
    fake = FakeTransport(
        HttpResponse(200, {"success": True, "creditsUsed": int(0.66 / price)}),
        TimeoutError(),
    )
    research = request("firecrawl.search", cap=0.72)
    deployment = replace(deployment, prices=replace(deployment.prices, models={}))
    receipt = run(research, deployment, store, fake, keys, no_pipeline)
    assert receipt.reason == "zdr_preflight_budget"
    assert len(fake.requests) == 2
    assert len(receipt.collection_fees) == 2
    assert_no_content(fake)


def test_private_admission_includes_unpriced_collection_reservation(deployment):
    research = request("firecrawl.search", retention="no_capture", cap=0.50)
    decision = evaluate(research, deployment)
    assert decision["setups"]["firecrawl.search"]["available"]
    assert not decision["available"]
    assert "collection reservation" in decision["budget"]["reason"]


def test_private_reservation_covers_both_firecrawl_followups(deployment):
    setup = deployment.setups["firecrawl.search.loop2"]
    upper = private_collection_upper(setup, deployment.prices)
    assert upper == pytest.approx(1.81)


@pytest.mark.parametrize(
    "setup_id", ["claude-native.research", "claude-native.research.sonnet"]
)
def test_zdr_claude_research_requires_its_tools(deployment, store, keys, setup_id):
    research = request(setup_id, cap=100)
    reason = "ZDR policy disables all retrieval tools for this setup."
    assert evaluate(research, deployment)["setups"][setup_id]["reason"] == reason
    transport = FakeTransport()
    with pytest.raises(RodError, match=reason):
        run(research, deployment, store, transport, keys, no_pipeline)
    assert not transport.requests

    setup = deployment.setups[setup_id]
    target = next(profile_targets(setup))
    rule = find_rule(deployment, target.provider, target.route)
    with pytest.raises(TransportError, match="zdr_route_unavailable"):
        apply_controls(target, rule, setup.profile.params)

    standard = replace(research, retention="standard")
    assert evaluate(standard, deployment)["setups"][setup_id]["available"]


@pytest.mark.parametrize("pinned", [False, True])
def test_private_anthropic_request_preserves_api_version(deployment, keys, pinned):
    research = request("claude-native.research", retention="no_capture", cap=100)
    profile = deployment.setups[research.setups[0]].profile
    headers = dict(profile.headers) if pinned else {}
    fake = FakeTransport(HttpResponse(200, {}))
    with RunKeys("byok", keys).scope() as key_scope:
        gate = RunTransport(
            research,
            deployment,
            key_scope,
            tuple(profile_targets(deployment.setups[research.setups[0]])),
            guard=OutboundGuard(()),
            cap=100,
            transport=fake,
        )
        gate.preflight()
        gate.request(
            profile.method,
            profile.endpoint,
            headers=headers,
            json_body=profile.params,
            timeout_seconds=1,
        )
    version = profile.headers["anthropic-version"] if pinned else "2023-06-01"
    assert fake.headers == [
        {"anthropic-version": version, "x-api-key": keys["anthropic"]}
    ]


def test_empty_private_search_settles_known_credits(deployment, store, keys):
    research = request("firecrawl.search", retention="no_capture")
    fake = FakeTransport(
        HttpResponse(200, {"success": True, "creditsUsed": 1, "data": {"web": []}})
    )

    def collect(local):
        cell = local.collect(
            research.setups[0], local.plan["frozen_set"]["questions"][0]
        )

        assert cell["status"] == "empty"
        assert not cell.get("items")

    receipt = run(research, deployment, store, fake, keys, collect)
    assert receipt.status == "succeeded"
    assert receipt.reason is None
    assert not receipt.cost_unknown
    assert receipt.cost_usd == deployment.prices.vendors["firecrawl"]["usd_per_credit"]


def test_registry_routes_and_basis(deployment):
    assert evaluate(request("firecrawl.search"), deployment)["available"]
    refused = evaluate(request("firecrawl.research"), deployment)
    assert not refused["available"] and "no ZDR basis" in refused["reason"]
    eu = evaluate(request("parallel.search.eu-basic"), deployment)
    assert eu["available"]
    assert {
        route: row["basis"]
        for route, row in eu["setups"]["parallel.search.eu-basic"]["zdr_routes"].items()
    } == {
        "search.eu.basic": "default_endpoint",
        "extract.eu.fast": "default_endpoint",
    }
    refused = evaluate(request("parallel.research.pro"), deployment)
    assert not refused["available"] and "self-attestation" in refused["reason"]
    assert "no ZDR basis" in evaluate(request("tavily.search"), deployment)["reason"]


def test_admin_attestation_storage_scope_and_live_transport(tmp_path, deployment, keys):
    records = AttestationStore(tmp_path / "host-attestations.sqlite3")
    records.attest(
        "parallel", "account-a", admin="admin", note="Provider terms checked"
    )
    stored = AttestationStore(tmp_path / "host-attestations.sqlite3").list()
    assert (
        len(stored) == 1
        and stored[0].note
        and stored[0].attested_at
        and stored[0].attested_by == "admin"
    )
    host = replace(
        request("parallel.research.pro", key_mode="host"), zdr_self_attested=()
    )
    byok = replace(host, keys="byok")
    deployment = replace(
        deployment, attestations=stored, host_accounts={"parallel-web": "account-a"}
    )
    assert evaluate(host, deployment)["available"]
    assert not evaluate(byok, deployment)["available"]
    assert not evaluate(
        host, replace(deployment, host_accounts={"parallel-web": "account-b"})
    )["available"]
    assert not evaluate(
        host, replace(deployment, host_accounts={"parallel": "account-a"})
    )["available"]
    targets = tuple(profile_targets(deployment.setups[host.setups[0]]))
    fake = FakeTransport()
    with RunKeys("byok", keys).scope() as key_scope:
        with pytest.raises(RodError, match="self-attestation"):
            RunTransport(
                byok,
                deployment,
                key_scope,
                targets,
                guard=OutboundGuard(()),
                cap=5,
                transport=fake,
            )
        self_attested = replace(byok, zdr_self_attested=("parallel",))
        assert evaluate(self_attested, deployment)["available"]
        transport = RunTransport(
            self_attested,
            deployment,
            key_scope,
            targets,
            guard=OutboundGuard(()),
            cap=5,
            transport=fake,
        )
        assert transport.bases == {
            "parallel": {"research": "self-attested by the user"}
        }
        transport.preflight()
    records.revoke("parallel", "account-a")
    assert not evaluate(host, replace(deployment, attestations=records.list()))[
        "available"
    ]
    assert not fake.requests


def test_parallel_eu_search_and_extract_on_real_request_builders(
    deployment, store, keys
):
    fake = FakeTransport(
        HttpResponse(
            200,
            {
                "results": [
                    {"url": "https://example.com/", "excerpts": ["A standards page."]}
                ]
            },
        ),
        HttpResponse(
            200,
            {"results": [{"url": "https://example.com/", "full_content": "The page."}]},
        ),
    )
    research = request("parallel.search.eu-basic")

    def collect(local):
        return local.collect(
            research.setups[0],
            local.plan["frozen_set"]["questions"][0],
            writer={"objective": QUESTION, "keyword_queries": ["museum lighting"]},
        )

    receipt = run(research, deployment, store, fake, keys, collect)
    assert receipt.status == "succeeded"
    assert [url for _, url, _ in fake.requests] == [
        "https://eu.parallel.ai/v1/search",
        "https://eu.parallel.ai/v1/extract",
    ]
    assert [body["mode"] for _, _, body in fake.requests] == ["basic", "fast"]
    for _, _, body in fake.requests:
        assert not body.keys() & {"max_results", "advanced_settings", "session_id"}


@pytest.mark.parametrize("retention", ["zdr", "no_capture"])
def test_fixture_run_artifacts_diagnostics_and_restart(
    tmp_path, deployment, store, keys, caplog, retention
):
    key = keys["firecrawl"]
    page = {"text": TOPIC + " sample source", "status": "ok"}
    research = request("firecrawl.search", retention=retention, kit="gtm")
    probes = [HttpResponse(200, {"success": True})] * (2 if retention == "zdr" else 0)
    response = HttpResponse(
        200,
        {
            "success": True,
            "creditsUsed": 1,
            "data": {
                "web": [
                    {
                        "url": "https://example.com/",
                        "description": "sample",
                        "markdown": "sample source",
                    }
                ]
            },
        },
    )
    fake = FakeTransport(*probes, response)
    root = tmp_path / "desk"
    log_path = root / "fixture.log"
    handler = logging.FileHandler(log_path, encoding="utf-8")
    logger = logging.getLogger("rod-fixture")
    logger.addHandler(handler)
    fake_clock = [0.0]
    store.artifacts._clock = lambda: fake_clock[0]

    def pipeline(local):
        assert local.kernel == "local"
        document = local.plan
        q = document["frozen_set"]["questions"][0]
        logger.warning("Request %s", document, extra={"key": key})
        local.checkpoints["one"] = local.collect(research.setups[0], q)
        assert local.capture("https://example.com/") == page
        return {"md": q["text"], "json": page, "html": "<p>Fixture</p>"}

    def fetch(url, *, guard):
        guard(url)
        return page

    def fail(local):
        try:
            raise RuntimeError(f"{key} {QUESTION} {NEVER_SEND} {TOPIC}")
        except RuntimeError:
            logger.exception("Failure %s", local.plan, stack_info=True)
            raise

    try:
        completed = run_private(
            research,
            deployment,
            owner="owner",
            store=store,
            pipeline=pipeline,
            transport=fake,
            byok=keys,
            fetch_page=fetch,
            **ACKS,
        )
        assert completed.status == "succeeded"
        assert store.artifacts.get("other", completed.run_id) is None
        bundle = store.artifacts.get("owner", completed.run_id)
        assert bundle["md"] == QUESTION
        assert store.artifacts.get("owner", completed.run_id) == bundle
        fake_clock[0] = 3600
        assert store.artifacts.get("owner", completed.run_id) is None
        store.artifacts.put("owner", completed.run_id, bundle)
        store.artifacts.discard("other", completed.run_id)
        assert store.artifacts.get("owner", completed.run_id) == bundle
        store.artifacts.discard("owner", completed.run_id)
        assert store.artifacts.get("owner", completed.run_id) is None
        failed = run(research, deployment, store, FakeTransport(*probes), keys, fail)
        assert failed.status == "failed" and failed.reason == "run_failed"
        assert store.artifacts.get("owner", failed.run_id) is None
        interrupted = Receipt(research.setups)
        store.save(interrupted)
        with closing(sqlite3.connect(root / "private-runs.sqlite3")) as first:
            first.execute("SELECT count(*) FROM receipts").fetchone()
            store.close()
            restarted = PrivateRunStore(root)
            try:
                row = first.execute(
                    "SELECT receipt FROM receipts WHERE run_id=?", (interrupted.run_id,)
                ).fetchone()
                assert json.loads(row[0])["reason"] == "not_resumable"
                assert restarted.artifacts.get("owner", completed.run_id) is None
                assert {
                    path.name for path in (root / "runs").rglob("*") if path.is_file()
                } == {"receipt.json"}
                assert (root / "private-runs.sqlite3-wal").exists()
                assert (root / "private-runs.sqlite3-shm").exists()
                for path in root.rglob("*"):
                    if path.is_file():
                        data = path.read_bytes()
                        assert all(
                            value.encode() not in data
                            for value in (*keys.values(), QUESTION, NEVER_SEND, TOPIC)
                        )
            finally:
                restarted.close()
        assert all(
            value not in caplog.text
            for value in (*keys.values(), QUESTION, NEVER_SEND, TOPIC)
        )
    finally:
        logger.removeHandler(handler)
        handler.close()


def test_zdr_switches_on_requests_built_by_profiles(deployment, keys):
    for setup_id, provider, changes in (
        (
            "openai-responses.research",
            "openai",
            {
                "store": True,
                "background": True,
                "previous_response_id": "old",
                "conversation": "old",
            },
        ),
        (
            "xai-grok.research",
            "xai",
            {
                "store": True,
                "background": True,
                "previous_response_id": "old",
                "deferred": True,
            },
        ),
        (
            "firecrawl.search",
            "firecrawl",
            {
                "sources": [{"type": "images"}],
                "domainTools": [{"name": "lookup"}],
                "scrapeOptions": {"formats": ["screenshot", "markdown"]},
            },
        ),
    ):
        research = request(setup_id)
        setup = deployment.setups[setup_id]
        targets = tuple(profile_targets(setup))
        fixture = (
            [xai_response()] * 2
            if provider == "xai"
            else [HttpResponse(200, {"success": True})]
            * (3 if provider == "firecrawl" else 1)
        )
        fake = FakeTransport(*fixture)
        body = {**setup.profile.params, **changes}
        with RunKeys("byok", keys).scope() as key_scope:
            gate = RunTransport(
                research,
                deployment,
                key_scope,
                targets,
                guard=OutboundGuard(()),
                cap=5,
                transport=fake,
            )
            gate.preflight()
            gate.request(
                setup.profile.method,
                setup.profile.endpoint,
                headers={},
                json_body=body,
                timeout_seconds=1,
            )
        sent = fake.requests[-1][2]
        if provider == "firecrawl":
            assert sent["enterprise"] == ["zdr"]
            assert sent["sources"] == [{"type": "web"}]
            assert sent["scrapeOptions"]["formats"] == ["markdown"]
            assert "domainTools" not in sent
        else:
            assert sent["store"] is False
            assert not sent.keys() & {
                "background",
                "previous_response_id",
                "conversation",
                "deferred",
            }
        assert all(body[key] == value for key, value in changes.items())


def test_key_checks_are_limited_and_sanitized(keys, caplog):
    for provider, key in keys.items():

        class EchoingCheck:
            def request(self, *args, **kwargs):
                logging.getLogger("provider").warning("Credential %s", key)
                raise RuntimeError(key)

        assert check_key(provider, key, transport=EchoingCheck()) == {
            "ok": False,
            "reason": "key_check_unavailable",
        }
        assert check_key(
            provider, key, transport=FakeTransport(HttpResponse(200, {}))
        ) == {"ok": True, "reason": "accepted"}
        assert key not in caplog.text


def test_redacts_on_handlers_installed_during_standard_run(keys, tmp_path):
    key = keys["openai"]
    logger = logging.getLogger("credential-fixture")
    with redact((key,)):
        path = tmp_path / "logger.txt"
        handler = logging.FileHandler(path, encoding="utf-8")
        logger.addHandler(handler)
        try:
            try:
                raise ValueError(key)
            except ValueError:
                logger.exception("Unexpected provider failure")
            logger.warning("Visible non-secret marker")
            logger.warning("Unexpected credential field", extra={"key": key})
        finally:
            logger.removeHandler(handler)
            handler.close()
    assert path.read_text().strip() == "Visible non-secret marker"


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
def test_private_interruption_records_failure(deployment, store, keys, interrupt):
    def pipeline(_):
        raise interrupt

    with pytest.raises(interrupt):
        run(
            request("firecrawl.search", retention="no_capture"),
            deployment,
            store,
            FakeTransport(),
            keys,
            pipeline,
        )
    with closing(store._connect()) as db:
        [(text,)] = db.execute("SELECT receipt FROM receipts").fetchall()
    receipt = json.loads(text)
    assert (receipt["status"], receipt["reason"]) == ("failed", "not_resumable")
    assert store.artifacts.get("owner", receipt["run_id"]) is None


@pytest.mark.parametrize("setup", ["tavily.search", "brave.answers"])
def test_unpriced_setup_is_refused_before_admission(deployment, store, keys, setup):
    research = request(setup, retention="no_capture", cap=100, attested=())
    reason = "This setup has no collection cost bound for private runs."
    assert evaluate(research, deployment)["setups"][setup]["reason"] == reason
    transport = FakeTransport()
    with pytest.raises(RodError, match=reason):
        run(research, deployment, store, transport, keys, no_pipeline)
    assert not transport.requests
    with closing(store._connect()) as db:
        assert not db.execute("SELECT run_id FROM receipts").fetchall()


@pytest.mark.parametrize("minutes", [None, 10])
def test_openai_zdr_research_uses_synchronous_timeout(deployment, store, keys, minutes):
    research = request("openai-responses.research", cap=100)
    research = replace(
        research, budget=replace(research.budget, deadline_minutes=minutes)
    )
    transport = FakeTransport(xai_response())

    def collect(local):
        return local.collect(
            research.setups[0], local.plan["frozen_set"]["questions"][0]
        )

    receipt = run(research, deployment, store, transport, keys, collect)
    assert receipt.status == "succeeded"
    assert len(transport.requests) == 1
    assert "background" not in transport.requests[0][2]
    assert transport.timeouts == (
        [1200] if minutes is None else [pytest.approx(600, abs=2)]
    )


@pytest.mark.parametrize(
    "kind, reason", [("trickle", "fetch_timeout"), ("dns", "connection_failed")]
)
def test_private_capture_bounds_worker(
    deployment, store, keys, monkeypatch, kind, reason
):
    code = """
import socket, sys, time
from sew.page_capture import serve
from sew.insight.capture import capture_failed

def fetch(url, *, guard):
    guard(url)
    if sys.argv[1] == 'dns':
        raise socket.gaierror('offline fixture')
    for _ in range(100):
        sys.stdout.write(' ')
        sys.stdout.flush()
        time.sleep(0.05)

serve(fetch, capture_failed, guarded=True)
"""
    monkeypatch.setattr(
        capture, "_child_command", lambda *, guarded: fixture_capture_child(code, kind)
    )
    monkeypatch.setattr(
        "sew.rod.runtime.capture_page", partial(capture.capture_page, fetch_seconds=1.5)
    )
    research = request("firecrawl.search", retention="no_capture")

    def pipeline(local):
        return local.capture("https://example.com/")

    receipt = run(research, deployment, store, FakeTransport(), keys, pipeline)
    assert receipt.status == "succeeded"
    assert store.artifacts.get("owner", receipt.run_id) == capture.capture_failed(
        reason
    )


def fixture_capture_child(code, *args):
    lib = Path(__file__).resolve().parents[1] / "lib" / "python"
    return [
        sys.executable,
        "-c",
        "import sys; sys.path.insert(0, sys.argv.pop(1))\n" + code,
        str(lib),
        *args,
    ]


def test_private_worker_rejects_redirect_before_fetch(monkeypatch):
    code = """
from sew.page_capture import serve
from sew.insight.capture import capture_failed

def fetch(url, *, guard):
    guard(url)
    guard('https://example.com/orchid-launch-phrase')
    raise AssertionError('redirect was allowed')

serve(fetch, capture_failed, guarded=True)
"""
    monkeypatch.setattr(
        capture, "_child_command", lambda *, guarded: fixture_capture_child(code)
    )
    checked = []

    def guard(url):
        checked.append(url)
        OutboundGuard([NEVER_SEND]).check(url)

    with pytest.raises(ValueError, match="never_send"):
        capture.capture_page("https://example.com/", guard=guard)
    assert len(checked) == 2


def test_private_search_threads_suppress_content(caplog):
    def search(query):
        logging.getLogger("private-search").warning("%s", query)
        return {"query": query}

    with redact(private=True):
        assert (
            len(search_round([TOPIC, QUESTION], search, pace_seconds=0, sleep=None))
            == 2
        )
    assert not caplog.records


def test_resolved_host_key_is_redacted(keys, caplog):
    key = keys["openai"]

    class Resolver:
        def resolve(self, credential):
            return key, "fixture"

    with RunKeys("host", resolver=Resolver()).scope() as scope:
        scope.resolve("openai")
        logging.getLogger("host-key").warning("%s", key)
    assert not caplog.records


def test_host_keys_ignore_the_test_host(monkeypatch, tmp_path):
    monkeypatch.setenv("SEW_XAI_API_KEY", uuid4().hex)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(f"SEW_OPENAI_API_KEY={uuid4().hex}\n")
    with RunKeys("host").scope() as scope:
        for credential in ("xai", "openai"):
            with pytest.raises(RodError, match="direct API key"):
                scope.resolve(credential)


def test_xai_http_error_does_not_claim_missing_attestation(deployment, store, keys):
    research = request("xai-grok.research")
    transport = FakeTransport(xai_response(), HttpResponse(503, {"error": "outage"}))

    collected = []

    def pipeline(local):
        cell = local.collect(
            research.setups[0], local.plan["frozen_set"]["questions"][0]
        )
        collected.append(cell["status"])
        return cell

    receipt = run(research, deployment, store, transport, keys, pipeline)
    assert collected == ["temporarily_unavailable"]
    assert receipt.reason is None
    assert len(transport.requests) == 2


def test_firecrawl_pdf_allowance_is_reserved_before_send(deployment, store, keys):
    research = request("firecrawl.search", retention="no_capture")
    transport = FakeTransport()

    def pipeline(local):
        # Simulate the balance left after earlier calls in the admitted run.
        local._remaining = 0.30
        return local.collect(
            research.setups[0], local.plan["frozen_set"]["questions"][0]
        )

    receipt = run(research, deployment, store, transport, keys, pipeline)
    assert receipt.reason == "run_budget_exhausted"
    assert not transport.requests


def test_startup_skips_current_mirrors_and_repairs_missing_ones(store, monkeypatch):
    receipts = [Receipt(("firecrawl.search",)) for _ in range(3)]
    for receipt in receipts:
        receipt.finish()
        store.save(receipt)
    for receipt in receipts[1:]:
        (store._root / "runs" / receipt.run_id / "receipt.json").unlink()
    mirror = PrivateRunStore._mirror
    repairs = []

    def repair(self, run_id, text):
        repairs.append(run_id)
        if run_id == receipts[1].run_id:
            raise PermissionError("fixture denies write")
        mirror(self, run_id, text)

    monkeypatch.setattr(PrivateRunStore, "_mirror", repair)
    reopened = PrivateRunStore(store._root)
    reopened.close()
    assert set(repairs) == {receipt.run_id for receipt in receipts[1:]}
    assert (store._root / "runs" / receipts[2].run_id / "receipt.json").is_file()


def test_zdr_admission_includes_xai_probe(deployment):
    setup = "xai-grok.research"
    upper = private_collection_upper(deployment.setups[setup], deployment.prices)
    decision = evaluate(request(setup, cap=upper), deployment)
    assert not decision["available"]
    assert "ZDR probes" in decision["budget"]["reason"]


@pytest.mark.parametrize("failed_status, known", [(429, True), (503, False)])
def test_partial_private_collection_keeps_evidence_and_meters_cost(
    deployment, store, keys, monkeypatch, failed_status, known
):
    from sew.rod import runtime

    setup = "brave.search.split"
    research = request(setup, retention="no_capture")
    measured_cost = 0.01
    transport = FakeTransport(
        HttpResponse(200, {"total_cost_usd": measured_cost}),
        HttpResponse(failed_status, {}),
    )
    cell = {"status": "partial", "items": [{}]}

    def execute_partial_cell(profile, question, *, transport, **kwargs):
        url = "https://api.search.brave.com/res/v1/llm/context"
        for query in ("lighting standards", "museum lighting"):
            transport.request(
                "POST", url, headers={}, json_body={"q": query}, timeout_seconds=1
            )
        return cell

    monkeypatch.setattr(runtime, "execute_cell", execute_partial_cell)

    def collect(local):
        before = local._remaining
        assert local.collect(setup, local.plan["frozen_set"]["questions"][0]) == cell
        upper = private_collection_upper(deployment.setups[setup], deployment.prices)
        assert local._remaining == pytest.approx(
            before - (measured_cost if known else upper)
        )
        return {"ok": True}

    receipt = run(research, deployment, store, transport, keys, collect)
    assert receipt.reason is None
    assert len(transport.requests) == 2
    assert receipt.cost_unknown is not known
    assert receipt.cost_usd == pytest.approx(measured_cost)


def test_inflight_spend_and_model_slots_are_reserved(deployment):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from types import SimpleNamespace

    from sew.rod.budget import NO_BUDGET
    from sew.rod.runtime import LocalRun

    from sew.rod.planner import plan

    document = plan(request("brave.search", retention="no_capture"), deployment)
    document["caps"].update(max_usd=1, max_model_calls=1)
    local = LocalRun(
        document,
        deployment,
        None,
        SimpleNamespace(spent=0),
        Receipt(()),
        lambda _: None,
        NO_BUDGET,
        fetch_page=None,
        deadline=None,
    )
    started, release = Event(), Event()

    def send():
        started.set()
        assert release.wait(5)

    def meter(_):
        return 0.1, {}, None

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(local._perform, 0.8, send, meter, model_call=True)
        try:
            assert started.wait(5)
            with pytest.raises(TransportError, match="run_budget_exhausted"):
                local._perform(0.8, send, meter)
            with pytest.raises(TransportError, match="run_model_call_limit"):
                local._perform(0.1, send, meter, model_call=True)
        finally:
            release.set()
        future.result()
    assert local._remaining == pytest.approx(0.9)
