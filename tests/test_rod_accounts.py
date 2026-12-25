"""Offline coverage of the authenticated research desk boundary."""

import json
import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from functools import partial
from hashlib import sha256
from threading import Thread
from uuid import uuid4

import pytest
import yaml

from sew.cli import main
from sew.rod import cli, credentials, desk as desk_module, service
from sew.rod.credentials import RunKeys
from sew.rod.drafts import ExpansionReply
from sew.rod.jobs import owner_id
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
        assert viewer("POST", path + "/cancel", {})[0] == 404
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
            admin(
                "PATCH",
                "/v1/admin/users/researcher",
                {"role": "viewer", "per_run_usd": 2},
            )[0]
            == 200
        )
        assert researcher("POST", f"/v1/runs/{row['id']}/cancel", {})[2] == {
            "state": "cancelled"
        }
        audit = admin("GET", "/v1/admin/audit")[2]["audit"]
        assert (
            audit[0]["plan_digest"] == plan["plan_digest"] and audit[0]["cost_usd"] == 0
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


def test_malformed_admin_target_and_provider_are_refused_with_400(config):
    make, _ = config
    cfg = make(auth=AUTH, byok_self_attestation=False)
    with api(cfg, transport=FakeTransport()) as (call, desk):
        desk.accounts.add("admin", "admin", {})
        admin = client(call, cfg, "admin")
        attestations = "/v1/admin/zdr-attestations"
        for method, path, body in (
            ("PATCH", "/v1/admin/users/%ff", {"role": "viewer"}),
            ("POST", "/v1/keys/check", {"provider": [], "key": uuid4().hex}),
            ("POST", "/v1/keys/check", {"provider": {}}),
            ("POST", attestations, {"provider": [], "account": "fixture-account"}),
            ("DELETE", attestations, {"provider": [], "account": "fixture-account"}),
            ("POST", attestations, {"provider": {}, "account": "fixture-account"}),
        ):
            status, _, refusal = admin(method, path, body)
            assert (status, sorted(refusal)) == (400, ["error"]), (method, path)
        assert desk.accounts.users().keys() == {"admin"}
        assert admin("GET", attestations)[2]["attestations"] == []


def test_zdr_run_refuses_reattestation_before_call_admission(config, monkeypatch):
    make, _ = config
    cfg = make(auth=AUTH)
    keys = {"current": uuid4().hex}

    class Resolver:
        def resolve(self, name):
            return keys["current"], "fixture"

    monkeypatch.setattr(credentials, "CredentialResolver", Resolver)
    with api(cfg, transport=FakeTransport()) as (call, desk):
        desk.accounts.add("admin", "admin", {})
        admin = client(call, cfg, "admin")
        path = "/v1/admin/zdr-attestations"
        body = {"provider": "openai", "account": "fixture-account", "note": "Fixture"}
        assert admin("POST", path, body)[0] == 201
        options = ExpansionOptions(retention="zdr", keys="host")
        target = model_target(desk.deployment.expansion)
        def read_attestation():
            # The admin HTTP handler takes the desk lock on its own thread.
            assert admin("GET", path)[0] == 200

        provider = FakeTransport(event=read_attestation)
        identifier = uuid4().hex
        hooks = desk.store.hooks("run", owner_id("admin"), identifier)
        assert hooks.admit(5)

        def before_send():
            desk.store.budget_totals(owner_id("admin"))

        def metering():
            (raw,) = desk.store.db.execute(
                "SELECT receipt FROM budget_operations WHERE id=?", (identifier,)
            ).fetchone()
            return json.loads(raw)
        rotate_before_admission = False

        class Guard(OutboundGuard):
            def check(self, payload):
                super().check(payload)
                if rotate_before_admission:
                    # Wait for the admin thread to commit before admission resumes.
                    keys["current"] = uuid4().hex
                    assert admin("POST", path, body)[0] == 201

        def send():
            return transport.request(
                "POST",
                target.url,
                headers={},
                json_body={"model": target.model, "input": "fixture"},
                timeout_seconds=5,
            )

        with RunKeys("host").scope() as run_keys:
            transport = RunTransport(
                options,
                desk.deployment,
                run_keys,
                [target],
                guard=Guard(()),
                cap=5,
                transport=provider,
                hooks=hooks,
                before_send=before_send,
                current_deployment=lambda: desk.deployment,
                admission_lock=desk.store.lock,
            )
            transport.preflight()
            transport.meter_http.set(lambda *_: 0.01)
            assert send().status_code == 200
            # Re-attesting with the same key keeps the run sending.
            assert admin("POST", path, body)[0] == 201
            assert send().status_code == 200
            assert len(provider.calls) == 2
            assert metering() == {
                "cost_usd": "0.02",
                "in_flight": [],
                "cost_unknown": False,
            }
            rotate_before_admission = True
            provider.calls.clear()
            before = metering()
            with pytest.raises(TransportError) as refusal:
                send()
            assert refusal.value.reason == "zdr_attestation_required"
            assert transport.failure == "zdr_attestation_required"
            with pytest.raises(TransportError):
                send()
            transport.close()
        assert provider.calls == []
        assert metering() == before


def test_desk_zdr_expansion_refuses_reattestation_after_setup(config, monkeypatch):
    make, _ = config
    cfg = make(auth=AUTH)
    key = uuid4().hex

    class Resolver:
        def resolve(self, name):
            return key, "fixture"

    provider = FakeTransport()
    monkeypatch.setattr(credentials, "CredentialResolver", Resolver)
    monkeypatch.setattr(cli, "UrllibTransport", lambda **_: provider)
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)
    original_preflight = RunTransport.preflight
    updates = []

    def rotate_after_preflight(transport):
        nonlocal key
        original_preflight(transport)
        key = uuid4().hex
        updates.append(admin("POST", path, body)[0])

    monkeypatch.setattr(RunTransport, "preflight", rotate_after_preflight)
    with api(cfg) as (call, desk):
        desk.accounts.add("admin", "admin", {})
        admin = client(call, cfg, "admin")
        path = "/v1/admin/zdr-attestations"
        body = {"provider": "openai", "account": "fixture-account", "note": "Fixture"}
        assert admin("POST", path, body)[0] == 201

        status, _, draft = admin(
            "POST", "/v1/topics", {"topic": TOPIC, "retention": "zdr", **ACKS}
        )
        assert status == 202
        desk._expansions.drain()
        status, _, result = admin("GET", f"/v1/topics/{draft['id']}")
        assert status == 200
        assert updates == [201]
        assert provider.calls == []
        assert result["reason"] == "expansion_failed"
        assert result["receipt"]["cost_usd"] == 0.0
        spent, reserved = desk.store.budget_totals(owner_id("admin"))
        assert spent == {"host": 0, "byok": 0}
        assert reserved == 0


def use_cli(cfg, tmp_path, monkeypatch):
    monkeypatch.setenv("SEW_STATE_ROOT", str(cfg.host.state_root()))
    monkeypatch.setenv("SEW_CONFIG", str(tmp_path / "sew.yaml"))
    monkeypatch.setenv("SEW_MODE", "standalone")
    (tmp_path / "sew.yaml").write_text(
        yaml.safe_dump({"rod": {"auth": AUTH, "allowed_origins": [ORIGIN]}})
    )


def users(*args):
    return main(["rod", "users", *args])


def test_cli_promotes_an_auto_enrolled_login_and_one_admin_remains(
    config, tmp_path, monkeypatch, capsys
):
    make, _ = config
    cfg = make(auth=AUTH | {"unknown_identity": "researcher"})
    with api(cfg, transport=FakeTransport()) as (call, desk):
        operator = client(call, cfg, "operator")
        assert operator("POST", "/v1/plans", {"request": request()})[0] == 201
        assert desk.accounts.users()["operator"].role == "researcher"
        use_cli(cfg, tmp_path, monkeypatch)
        assert users("add", "--login", "operator", "--role", "admin") == 2
        assert "already enrolled" in capsys.readouterr().err
        assert users("set", "--login", "absent", "--role", "admin") == 2
        assert users("set", "--login", "operator") == 2
        assert users("set", "--login", "operator", "--role", "admin") == 0
        (row,) = operator("GET", "/v1/admin/users")[2]["users"]
        assert (row["role"], row["monthly_usd"]) == ("admin", 50)
        demote = "/v1/admin/users/operator", {"role": "researcher"}
        status, _, refusal = operator("PATCH", *demote)
        assert status == 400 and "one admin" in refusal["error"]
        assert users("set", "--login", "operator", "--role", "viewer") == 2
        assert desk.accounts.users()["operator"].role == "admin"
        assert operator("POST", "/v1/admin/users", {"login": "b", "role": "admin"})[0]
        assert operator("PATCH", *demote)[0] == 200
        audit = client(call, cfg, "b")("GET", "/v1/admin/audit")[2]["audit"]
        assert [(row["user"], row["action"], row["target"]) for row in audit] == [
            ("operator", "admin.users.patch", "operator"),
            ("operator", "admin.users.post", "b"),
            ("local-operator", "admin.users.set", "operator"),
            ("operator", "enroll", "operator"),
        ]


def test_cli_enrollment_refuses_while_the_desk_database_is_busy(
    config, tmp_path, monkeypatch, capsys
):
    make, _ = config
    cfg = make(auth=AUTH)
    with api(cfg, transport=FakeTransport()) as (call, desk):
        use_cli(cfg, tmp_path, monkeypatch)
        connect = sqlite3.connect
        monkeypatch.setattr(sqlite3, "connect", partial(connect, timeout=0.05))
        with closing(connect(desk.store.root / "desk.sqlite3")) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            assert users("add", "--login", "operator", "--role", "admin") == 2
            assert "Nothing was changed" in capsys.readouterr().err
            assert "operator" not in desk.accounts.users()
            blocker.rollback()
        assert users("add", "--login", "operator", "--role", "admin") == 0
        [entry] = client(call, cfg, "operator")("GET", "/v1/admin/audit")[2]["audit"]
        assert (entry["user"], entry["action"], entry["target"]) == (
            "local-operator",
            "admin.users.add",
            "operator",
        )


def test_admin_audit_names_the_changed_target(config, monkeypatch):
    make, _ = config
    cfg = make(
        auth=AUTH, worker_classes={"writer": [{"class": "fixture", "vendor": "openai"}]}
    )
    key = uuid4().hex

    class Resolver:
        def resolve(self, name):
            return key, "fixture"

    monkeypatch.setattr(credentials, "CredentialResolver", Resolver)
    with api(cfg, transport=FakeTransport()) as (call, desk):
        desk.accounts.add("admin", "admin", {})
        admin = client(call, cfg, "admin")
        attestation = {"provider": "openai", "account": "fixture-account"}
        for method, route, body in (
            ("POST", "users", {"login": "peer", "role": "researcher"}),
            ("PATCH", "users/peer", {"per_run_usd": 2}),
            ("PATCH", "providers", {"xai": False, "exa": True}),
            ("PATCH", "models", {"writer": {"fixture": "test-model"}}),
            ("POST", "zdr-attestations", attestation | {"note": "Fixture"}),
            ("DELETE", "zdr-attestations", attestation),
        ):
            assert admin(method, f"/v1/admin/{route}", body)[0] in {200, 201}
        audit = admin("GET", "/v1/admin/audit")[2]["audit"]
        assert [row["target"] for row in reversed(audit)] == [
            "peer",
            "peer",
            "exa,xai",
            "writer",
            "openai/fixture-account",
            "openai/fixture-account",
        ]


def test_attestation_resolves_the_host_key_outside_the_desk_lock(config, monkeypatch):
    make, _ = config
    cfg = make(auth=AUTH)
    held = []

    def lock_free(lock):
        acquired = []

        def probe():
            acquired.append(lock.acquire(blocking=False))
            if acquired[0]:
                lock.release()

        thread = Thread(target=probe)
        thread.start()
        thread.join()
        return acquired[0]

    class Resolver:
        def resolve(self, name):
            held.append(desk.store.db.in_transaction or not lock_free(desk.store.lock))
            return uuid4().hex, "fixture"

    monkeypatch.setattr(credentials, "CredentialResolver", Resolver)
    with api(cfg, transport=FakeTransport()) as (call, desk):
        desk.accounts.add("admin", "admin", {})
        desk.accounts.add("researcher", "researcher", {})
        body = {"provider": "openai", "account": "fixture-account", "note": "Fixture"}
        path = "/v1/admin/zdr-attestations"
        assert client(call, cfg, "researcher")("POST", path, body)[0] == 403
        assert client(call, cfg, "admin")("POST", path, body | {"extra": 1})[0] == 400
        assert held == []
        assert client(call, cfg, "admin")("POST", path, body)[0] == 201
        assert held == [False]
        assert desk.deployment.host_accounts["openai"] == "fixture-account"


def test_zdr_run_stops_sending_when_an_admin_disables_its_provider(config, monkeypatch):
    make, _ = config
    cfg = make(auth=AUTH)
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)

    def disable():
        desk.admin.settings("providers", {"xai": False})

    transport = FakeTransport(disable)
    desk = desk_module.Desk(cfg, transport=transport)
    try:
        desk.accounts.add("researcher", "researcher", {})
        owner = owner_id("researcher")
        plan = desk.make_plan(owner, {"request": request("zdr")})
        launch = {"confirm_token": plan["confirm_token"], "byok": {"xai": uuid4().hex}}
        record = desk.launch(owner, launch | ACKS)
        desk._executor.drain()
        current = desk.run(owner, record["id"], None)
        assert (current["state"], current["reason"]) == (
            "failed",
            "zdr_route_unavailable",
        )
        assert len(transport.calls) == 1
    finally:
        desk.close()


def test_run_listing_paginates_visible_rows(config, monkeypatch):
    make, _ = config
    cfg = make(auth=AUTH)
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)
    with api(
        cfg, pipeline=lambda *_: {"md": "fixture", "html": "fixture", "json": {}}
    ) as (call, desk):
        for login, role in [
            ("owner", "researcher"),
            ("peer", "researcher"),
            ("viewer", "viewer"),
        ]:
            desk.accounts.add(login, role, {"monthly_usd": 50})
        owner, peer, viewer = [
            client(call, cfg, login) for login in ("owner", "peer", "viewer")
        ]

        def launch(send, sharing):
            plan = send(
                "POST", "/v1/plans", {"request": {**request(), "sharing": sharing}}
            )[2]
            result = send(
                "POST",
                "/v1/runs",
                {"confirm_token": plan["confirm_token"], "byok": {"xai": uuid4().hex}},
            )[2]
            return result["id"]

        first = launch(owner, "team")
        launch(peer, "private")
        second = launch(peer, "team")
        third = launch(owner, "private")
        for send, expected in [
            (owner, [third, second, first]),
            (viewer, [second, first]),
        ]:
            path = "/v1/runs?limit=1"
            identifiers = []
            while path:
                status, _, page = send("GET", path)
                assert status == 200
                identifiers.extend(row["id"] for row in page["runs"])
                cursor = page.get("next_cursor")
                path = f"/v1/runs?limit=1&before={cursor}" if cursor else None
            assert identifiers == expected
        assert owner("GET", "/v1/runs?limit=101")[0] == 400
        assert owner("GET", "/v1/runs?before=bad")[0] == 400
