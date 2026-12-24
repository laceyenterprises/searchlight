"""Offline coverage of the authenticated research desk boundary."""

import os
from dataclasses import replace
from hashlib import sha256
from uuid import uuid4

import pytest
import yaml

from sew.cli import main
from sew.rod import credentials, desk as desk_module, service
from sew.rod.credentials import RunKeys
from sew.rod.drafts import ExpansionReply
from sew.rod.options import ExpansionOptions, provider_option
from sew.rod.transport import RunTransport, TransportError, model_target
from sew.topic.guards import OutboundGuard
from test_rod_service import (
    ACKS,
    ORIGIN,
    QUESTION,
    TOPIC,
    FakeTransport,
    Queue,
    api,
    request,
)
from test_rod_service import config as config
from test_rod_service import no_host_keys as no_host_keys

AUTH = {"mode": "proxy-header+secret", "secret_env": "DESK_TEST_SECRET"}


def client(call, cfg, role):
    def send(method, path, body=None):
        return call(
            method,
            path,
            body,
            {
                "Origin": ORIGIN,
                "Content-Type": "application/json",
                cfg.identity_header: role,
                cfg.secret_header: cfg.secret,
            },
        )

    return send


def test_proxy_enrollment_and_cli(config, tmp_path, monkeypatch):
    make, _ = config
    cfg = make(auth=AUTH)
    with api(cfg, transport=FakeTransport()) as (call, desk):
        outsider = client(call, cfg, "operator")
        assert outsider("GET", "/v1/catalog")[2] == {
            "error": "not enrolled; ask an admin"
        }
        item = {"login": "operator", "role": "admin"}
        assert outsider("POST", "/v1/admin/users", item)[0] == 403
        assert not desk.accounts.path.exists()
        monkeypatch.setenv("SEW_STATE_ROOT", str(cfg.host.state_root()))
        monkeypatch.setenv("SEW_CONFIG", str(tmp_path / "sew.yaml"))
        monkeypatch.setenv("SEW_MODE", "standalone")
        monkeypatch.delenv(AUTH["secret_env"], raising=False)
        (tmp_path / "sew.yaml").write_text(
            yaml.safe_dump(
                {
                    "rod": {
                        "auth": AUTH,
                        "allowed_origins": [ORIGIN],
                    }
                }
            )
        )
        assert (
            main(
                [
                    "rod",
                    "users",
                    "add",
                    "--login",
                    "operator",
                    "--role",
                    "admin",
                    "--monthly-usd",
                    "12",
                    "--per-run-usd",
                    "3",
                ]
            )
            == 0
        )
        (row,) = outsider("GET", "/v1/admin/users")[2]["users"]
        assert (row["role"], row["monthly_usd"], row["per_run_usd"]) == ("admin", 12, 3)
        assert os.stat(desk.accounts.path).st_mode & 0o777 == 0o600
        [entry] = outsider("GET", "/v1/admin/audit")[2]["audit"]
        assert (
            entry["action"] == "admin.users.add" and entry["user"] == "local-operator"
        )
        assert (
            outsider("POST", "/v1/admin/users", {"login": "helper", "role": "admin"})[0]
            == 201
        )


def test_public_identity_budget_and_byok(config, monkeypatch):
    make, _ = config
    cfg = make(
        profile="public",
        auth={"secret_env": AUTH["secret_env"]},
        budgets={"monthly_usd": 6, "per_run_usd": 5},
    )
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)
    assert cfg.auth_mode == "proxy-header+secret"
    assert cfg.unknown_identity == "researcher"
    with api(cfg, transport=FakeTransport()) as (call, desk):
        public = client(call, cfg, "public-researcher")
        status, _, result = public("GET", "/v1/catalog")
        assert status == 200 and result["keys"] == ["byok"]
        assert result["user"]["role"] == "researcher"
        assert result["user"]["per_run_usd"] == 5
        assert not desk.accounts.path.exists()
        assert (
            public(
                "POST",
                "/v1/admin/users",
                {"login": "public-researcher", "role": "admin"},
            )[0]
            == 403
        )
        assert (
            public("POST", "/v1/options/evaluate", {"request": request(keys="host")})[
                2
            ]["available"]
            is False
        )
        assert public("POST", "/v1/plans", {"request": request()})[0] == 201
        user = desk.accounts.users()["public-researcher"]
        assert (user.role, user.monthly_usd, user.per_run_usd) == ("researcher", 6, 5)
        assert public("POST", "/v1/topics", {"topic": TOPIC})[0] == 400


def test_proxy_authentication_bytes_and_direct_loopback(config, monkeypatch):
    make, env = config
    env[AUTH["secret_env"]] = "é" * 16
    cfg = make(auth=AUTH)
    compare = service.hmac.compare_digest
    evidence = []

    def checked(left, right):
        evidence.append((type(left), type(right), len(left), len(right)))
        return compare(left, right)

    monkeypatch.setattr(service.hmac, "compare_digest", checked)
    with api(cfg) as (call, desk):
        desk.accounts.add("researcher", "researcher", {})
        headers = {
            cfg.identity_header: "researcher",
            "Origin": ORIGIN,
            "Content-Type": "application/json",
        }
        for wrong in (None, b"", b"nonmatching", "ù".encode() * 16):
            supplied = {} if wrong is None else {cfg.secret_header: wrong}
            assert (
                call(
                    "POST", "/v1/plans", {"request": request()}, {**headers, **supplied}
                )[0]
                == 401
            )
        assert client(call, cfg, "researcher")("GET", "/v1/catalog")[0] == 200
        assert evidence == [(bytes, bytes, 32, count) for count in (0, 0, 11, 32, 32)]


ADMIN_ROUTES = [
    ("GET", "users"),
    ("POST", "users"),
    ("PATCH", "users/researcher"),
    ("GET", "providers"),
    ("PATCH", "providers"),
    ("GET", "zdr-attestations"),
    ("POST", "zdr-attestations"),
    ("DELETE", "zdr-attestations"),
    ("GET", "models"),
    ("PATCH", "models"),
    ("GET", "audit"),
]


def test_role_checks_sharing_and_audit(config, monkeypatch):
    make, _ = config
    cfg = make(auth=AUTH)
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)

    def pipeline(control, document, byok):
        return {"md": QUESTION, "html": QUESTION, "json": {"report": QUESTION}}

    with api(
        cfg,
        pipeline=pipeline,
        transport=FakeTransport(),
        expander=lambda _: ExpansionReply({"questions": [QUESTION]}),
    ) as (call, desk):
        for label in ("admin", "viewer", "researcher", "peer"):
            desk.accounts.add(label, label if label != "peer" else "researcher", {})
        admin, viewer, researcher, peer = [
            client(call, cfg, label)
            for label in ("admin", "viewer", "researcher", "peer")
        ]
        plan = researcher("POST", "/v1/plans", {"request": request()})[2]
        launch = {"confirm_token": plan["confirm_token"], "byok": {"xai": uuid4().hex}}
        run = researcher("POST", "/v1/runs", launch)[2]
        path = f"/v1/runs/{run['id']}"
        draft = researcher("POST", "/v1/topics", {"topic": TOPIC})[2]
        topic = f"/v1/topics/{draft['id']}"
        desk._executor.drain()
        desk._expansions.drain()
        for method, route in [
            ("POST", "/v1/topics"),
            ("GET", topic),
            ("POST", f"{topic}/questions"),
            ("POST", "/v1/keys/check"),
            ("POST", "/v1/options/evaluate"),
            ("POST", "/v1/plans"),
            ("POST", "/v1/runs"),
            ("POST", f"{path}/cancel"),
            ("POST", f"{path}/resume"),
            ("PATCH", f"{path}/sharing"),
            ("POST", f"{path}/discard"),
        ]:
            assert viewer(method, route, {} if method != "GET" else None)[0] == 403
        for method, route in ADMIN_ROUTES:
            for nonadmin in (viewer, researcher):
                assert (
                    nonadmin(
                        method, f"/v1/admin/{route}", {} if method != "GET" else None
                    )[0]
                    == 403
                )
        assert viewer("GET", "/v1/catalog")[0] == 200
        assert viewer("GET", "/v1/runs")[2] == {"runs": []}
        assert viewer("GET", "/healthz")[0] == 200
        for suffix in ("", "/report", "/evidence"):
            assert viewer("GET", path + suffix)[0] == 404
            assert admin("GET", path + suffix)[0] == 404
        assert peer("GET", topic)[0] == 404
        assert peer("PATCH", path + "/sharing", {"sharing": "team"})[0] == 404
        assert researcher("PATCH", path + "/sharing", {"sharing": "team"})[0] == 200
        assert viewer("GET", "/v1/runs")[2]["runs"][0]["id"] == run["id"]
        assert viewer("GET", path)[0] == 200
        assert viewer("GET", path + "/report")[2] == QUESTION
        assert peer("POST", path + "/cancel", {})[0] == 404
        assert viewer("GET", path + "/evidence")[0] == 404
        assert researcher("PATCH", path + "/sharing", {"sharing": "private"})[0] == 200
        assert viewer("GET", path)[0] == 404

        for retention in ("no_capture", "zdr"):
            prepared = researcher("POST", "/v1/plans", {"request": request(retention)})[
                2
            ]
            row = researcher(
                "POST",
                "/v1/runs",
                {**launch, "confirm_token": prepared["confirm_token"], **ACKS},
            )[2]
            desk._executor.drain()
            private = f"/v1/runs/{row['id']}"
            assert researcher("GET", private + "/report")[0] == 200
            assert (
                researcher("PATCH", private + "/sharing", {"sharing": "team"})[0] == 400
            )
            for other in (admin, viewer, peer):
                assert other("GET", private)[0] == 404
                assert other("GET", private + "/report")[0] == 404
        plan = researcher("POST", "/v1/plans", {"request": request()})[2]
        row = researcher(
            "POST", "/v1/runs", {**launch, "confirm_token": plan["confirm_token"]}
        )[2]
        assert (
            researcher("POST", f"/v1/runs/{row['id']}/cancel", {})[2]["state"]
            == "cancelled"
        )
        assert (
            admin(
                "PATCH",
                "/v1/admin/users/researcher",
                {"role": "viewer", "per_run_usd": 2},
            )[0]
            == 200
        )
        audit = admin("GET", "/v1/admin/audit")[2]["audit"]
        assert (
            audit[1]["plan_digest"] == plan["plan_digest"] and audit[1]["cost_usd"] == 0
        )
        assert {line["action"] for line in audit} == {
            "launch",
            "share",
            "cancel",
            "admin.users.patch",
        }
        assert {line["user"] for line in audit} == {"researcher", "admin"}
        assert QUESTION not in repr(audit)
        assert QUESTION.encode() not in b"".join(
            (desk.store.root / name).read_bytes() for name in ("users.json",)
        )
        assert not desk.transport.calls


def test_admin_provider_models_and_host_attestations(config, monkeypatch):
    make, _ = config
    cfg = make(
        auth=AUTH,
        byok_self_attestation=False,
        worker_classes={"writer": [{"class": "fixture", "vendor": "openai"}]},
    )
    key = uuid4().hex

    class Resolver:
        def resolve(self, name):
            return key, "fixture"

    monkeypatch.setattr(credentials, "CredentialResolver", Resolver)
    with api(cfg, transport=FakeTransport()) as (call, desk):
        desk.accounts.add("admin", "admin", {})
        admin = client(call, cfg, "admin")
        available = "/v1/admin/providers"
        models = "/v1/admin/models"
        attestations = "/v1/admin/zdr-attestations"
        assert admin("PATCH", available, {"xai": False})[2]["xai"] is False
        assert admin("GET", available)[2]["xai"] is False
        assert (
            admin("POST", "/v1/options/evaluate", {"request": request()})[2][
                "available"
            ]
            is False
        )
        assert admin("GET", models)[2] == {}
        for patch in (
            {"judge": {"fixture": "test-model"}},
            {"writer": {"other": "test-model"}},
            {"writer": {"fixture": " "}},
        ):
            assert admin("PATCH", models, patch)[0] == 400
        defaults = {"writer": {"fixture": "test-model"}}
        assert admin("PATCH", models, defaults)[2] == defaults
        assert desk.model_defaults() == defaults
        assert desk.deployment.writer == cfg.deployment.writer
        assert admin("GET", attestations)[2] == {
            "attestations": [],
            "byok_self_attestation": False,
        }
        body = {
            "provider": "openai",
            "account": "fixture-account",
            "note": "Fixture policy",
        }
        assert (
            admin("POST", attestations, body | {"byok_self_attestation": True})[0]
            == 400
        )
        assert admin("POST", attestations, body)[0] == 201
        assert (
            desk.deployment.host_account_keys["openai"]
            == sha256(key.encode()).hexdigest()
        )
        assert desk.deployment.host_accounts["openai"] == body["account"]
        assert (
            admin("GET", attestations)[2]["attestations"][0]["attested_by"] == "admin"
        )
        deployment = desk.deployment
        options = ExpansionOptions(retention="zdr", keys="host")
        target = model_target(deployment.expansion)
        byok_options = replace(options, keys="byok")
        assert not provider_option(byok_options, deployment, "openai", "model", "api")[
            "available"
        ]
        with RunKeys("host").scope() as keys:
            transport = RunTransport(
                options, deployment, keys, [target], guard=OutboundGuard(()), cap=5
            )
            assert transport.bases["openai"]["model"] == "admin-attested team account"
            transport.close()
        assert all(
            key.encode() not in file.read_bytes()
            for file in desk.store.root.rglob("*")
            if file.is_file()
        )
        key = uuid4().hex
        with RunKeys("host").scope() as keys:
            with pytest.raises(TransportError) as refusal:
                RunTransport(
                    options, deployment, keys, [target], guard=OutboundGuard(()), cap=5
                )
        assert refusal.value.reason == "zdr_attestation_required"
        assert admin(
            "DELETE", attestations, {"provider": "openai", "account": body["account"]}
        )[2]["attestations"][0]["revoked"]
        assert "openai" not in desk.deployment.host_accounts
