"""Offline checks of the public desk and its sidecar recipe."""

import json
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest
import yaml

from sew.cli import main
from sew.rod import config as desk_config
from sew.rod import service
from sew.rod.pipeline import validate_execution
from sew.rod.report import HTML_POLICY
from sew.rod.request import RodError
from test_rod_service import ORIGIN, FakeTransport, api, request
from test_rod_service import config as config
from test_rod_service import no_host_keys as no_host_keys


@pytest.fixture
def public_config(config):
    make, _ = config
    return make(profile="public", auth={"secret_env": "DESK_TEST_SECRET"})


def proxy_headers(config, identity="reader"):
    return {
        "Origin": ORIGIN,
        "Content-Type": "application/json",
        config.identity_header: identity,
        config.secret_header: config.secret,
    }


def test_serve_public_cli_selects_standalone_defaults(tmp_path, monkeypatch):
    path = tmp_path / "desk.yaml"
    path.write_text(
        yaml.safe_dump({"rod": {"profile": "team", "allowed_origins": [ORIGIN]}})
    )
    monkeypatch.setenv("SEW_CONFIG", str(path))
    monkeypatch.setenv("SEW_STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.delenv("SEW_MODE", raising=False)
    monkeypatch.setenv("ROD_PROXY_SECRET", uuid4().hex)
    monkeypatch.delenv("SEW_ROD_OVERLAY", raising=False)
    monkeypatch.setattr(
        desk_config, "resolve_host", lambda *_: pytest.fail("Host resolution called")
    )
    configs = []
    monkeypatch.setattr(service, "serve", configs.append)
    assert main(["rod", "serve", "--profile", "public"]) == 0
    (cfg,) = configs
    assert cfg.host.mode == "standalone"
    assert cfg.deployment.kernel == "local"
    assert not cfg.deployment.team_mode
    assert not cfg.deployment.host_accounts
    assert cfg.auth_mode == "proxy-header+secret"
    assert cfg.unknown_identity == "researcher"
    assert cfg.origins == (ORIGIN,)
    assert cfg.port == 8765 and cfg.socket is None
    with api(replace(cfg, port=0), transport=FakeTransport()) as (call, desk):
        status, _, payload = call("GET", "/v1/catalog", headers=proxy_headers(cfg))
        assert status == 200
        assert payload["keys"] == ["byok"]
        assert payload["retention"] == ["standard", "no_capture", "zdr"]
        assert payload["user"]["role"] == "researcher"
        assert payload["user"]["monthly_usd"] == 50
        assert payload["user"]["per_run_usd"] == 5
        assert (
            call("POST", "/v1/plans", {"request": request()}, proxy_headers(cfg))[0]
            == 201
        )
        assert desk.accounts.users()["reader"].role == "researcher"


def test_public_config_refuses_unsafe_overrides_and_uses_configured_retention(config):
    make, _ = config
    with pytest.raises(RodError, match="allowed_origins"):
        make(profile="public", allowed_origins=[])
    with pytest.raises(RodError, match=r"proxy-header\+secret"):
        make(profile="public", auth={"mode": "single-user"})
    for kernel in ("host", "command"):
        with pytest.raises(RodError, match="Local kernel"):
            make(profile="public", kernel=kernel)
    cfg = make(
        profile="public",
        auth={"secret_env": "DESK_TEST_SECRET"},
        retention_modes=["no_capture", "zdr"],
    )
    assert cfg.deployment.retention_modes == ("no_capture", "zdr")


def test_public_refuses_agent_route_and_host_keys(public_config):
    cfg = public_config
    transport = FakeTransport()
    headers = proxy_headers(cfg)
    agent = {**request(), "routes": ["agent"], "setups": ["grok-native.search"]}
    with api(cfg, transport=transport) as (call, _):
        status, _, result = call(
            "POST", "/v1/options/evaluate", {"request": agent}, headers
        )
        assert status == 200 and not result["available"]
        assert not result["routes"]["agent"]["available"]
        for rejected in (agent, request(keys="host")):
            assert call("POST", "/v1/plans", {"request": rejected}, headers)[0] == 400
        assert not transport.calls
    # The pipeline gate also covers persisted plans when a desk restarts.
    with pytest.raises(RodError, match="agent route is disabled"):
        validate_execution(
            {"retention": "standard", "keys": "byok", "cells": [{"arm_id": "grok-native.search"}]},
            cfg.deployment,
        )
    with pytest.raises(RodError, match="requires your own API keys"):
        validate_execution({"retention": "standard", "keys": "host"}, cfg.deployment)
    with pytest.raises(RodError, match="retention mode is disabled"):
        validate_execution(
            {"retention": "standard", "keys": "byok", "cells": []},
            replace(cfg.deployment, retention_modes=("zdr",)),
        )


def test_public_rate_limit_is_per_authenticated_identity(public_config, monkeypatch):
    cfg = public_config
    clock = [10.0]
    monkeypatch.setattr(service, "monotonic", lambda: clock[0])
    monkeypatch.setattr(service, "_PUBLIC_REQUESTS_PER_MINUTE", 2)
    monkeypatch.setattr(service, "_PUBLIC_IDENTITIES_PER_MINUTE", 2)
    first = proxy_headers(cfg)
    with api(cfg, transport=FakeTransport()) as (call, _):
        path = "/v1/catalog"
        assert (
            call(
                "GET", path, headers={cfg.identity_header: first[cfg.identity_header]}
            )[0]
            == 401
        )
        assert call("GET", path, headers=first)[0] == 200
        assert call("GET", path, headers=first)[0] == 200
        status, headers, _ = call("GET", path, headers=first)
        assert status == 429 and headers["Retry-After"] == "50"
        assert call("GET", path, headers=proxy_headers(cfg, "second"))[0] == 200
        third = proxy_headers(cfg, "third")
        assert call("GET", path, headers=third)[0] == 429
        clock[0] = 60.0
        assert call("GET", path, headers=first)[0] == 200
        assert call("GET", path, headers=third)[0] == 200


def test_public_http_caps_csrf_and_security_headers(public_config, monkeypatch):
    cfg = public_config
    headers = proxy_headers(cfg)
    transport = FakeTransport()
    response_limit = service._PUBLIC_RESPONSE_LIMIT
    monkeypatch.setattr(service, "_REQUEST_LIMIT", 128)
    monkeypatch.setattr(service, "_PUBLIC_RESPONSE_LIMIT", 1024)
    with api(cfg, transport=transport) as (call, desk):
        path = "/v1/keys/check"
        payload = {"provider": "xai", "key": uuid4().hex}
        assert (
            call("POST", path, payload, {**headers, "Origin": "https://other.example"})[
                0
            ]
            == 403
        )
        assert (
            call("POST", path, payload, {**headers, "Sec-Fetch-Site": "cross-site"})[0]
            == 403
        )
        assert (
            call("POST", path, payload, {**headers, "Content-Type": "text/plain"})[0]
            == 415
        )
        assert (
            call(
                "POST",
                path,
                payload,
                {k: v for k, v in headers.items() if k != "Origin"},
            )[0]
            == 403
        )
        body = json.dumps(payload)
        assert call("POST", path, body.ljust(129), headers)[0] == 413
        assert not transport.calls
        status, response, result = call("POST", path, body.ljust(128), headers)
        assert status == 200 and result["ok"] and len(transport.calls) == 1
        assert response["Cache-Control"] == "no-store"
        assert response["Referrer-Policy"] == "no-referrer"
        assert response["X-Content-Type-Options"] == "nosniff"
        assert response["X-Frame-Options"] == "DENY"
        assert response["Cross-Origin-Opener-Policy"] == "same-origin"
        assert response["Cross-Origin-Resource-Policy"] == "same-origin"
        assert response["Strict-Transport-Security"] == "max-age=31536000"
        assert "camera=()" in response["Permissions-Policy"]
        assert "frame-ancestors 'none'" in response["Content-Security-Policy"]
        report_path = f"/v1/runs/{uuid4().hex}/report?format=html"
        monkeypatch.setattr(desk, "report", lambda *_, **_kwargs: {"html": "é" * 512})
        status, response, _ = call("GET", report_path, headers=headers)
        assert status == 200 and response["Content-Length"] == "1024"
        assert response["Content-Security-Policy"] == HTML_POLICY
        monkeypatch.setattr(desk, "report", lambda *_, **_kwargs: {"html": "é" * 513})
        status, response, result = call("GET", report_path, headers=headers)
        assert status == 413 and result == {
            "error": "Response exceeds the desk size limit."
        }
        assert int(response["Content-Length"]) <= 1024
        assert response["X-Frame-Options"] == "DENY"
        monkeypatch.setattr(service, "_PUBLIC_RESPONSE_LIMIT", response_limit)
        status, response, _ = call("GET", "/")
        assert (
            status == 200 and response["Content-Security-Policy"] == service.UI_POLICY
        )


def test_json_response_precheck_stops_at_cumulative_string_budget():
    class Items(list):
        def __iter__(self):
            yield {"first": ["a" * 45]}
            yield ("b" * 45,)
            pytest.fail("JSON precheck scanned past the response budget")

    with pytest.raises(service.ResponseTooLarge):
        service._bounded_body(Items(), is_json=True, limit=100)


def test_container_recipe_is_loopback_only_without_published_ports():
    recipe = Path(__file__).resolve().parents[1] / "deploy" / "rod"
    services = yaml.safe_load((recipe / "compose.yaml").read_text())["services"]
    desk = services["desk"]
    assert desk["network_mode"] == "service:proxy" and "proxy" in services
    assert not desk.keys() & {"ports", "expose", "networks", "entrypoint", "command"}
    assert desk["build"] == {"context": "../..", "dockerfile": "deploy/rod/Dockerfile"}
    assert desk["tmpfs"] == ["/tmp:rw,noexec,nosuid,nodev,size=64m"]
    assert "SEW_CONFIG=/etc/research-desk/desk.yaml" in desk["environment"]
    assert any(
        mount.endswith(":/etc/research-desk/desk.yaml:ro") for mount in desk["volumes"]
    )
    config_file = recipe / "desk.example.yaml"
    cfg = desk_config.load_config(
        {"SEW_CONFIG": str(config_file), "ROD_PROXY_SECRET": uuid4().hex}
    )
    assert cfg.deployment.profile == "public"
    assert cfg.socket is None and cfg.port == 8765
    dockerfile = (recipe / "Dockerfile").read_text().splitlines()
    assert not any(line.upper().startswith("EXPOSE ") for line in dockerfile)
    runtime = dockerfile[dockerfile.index("FROM ${PYTHON_IMAGE}") + 1 :]
    assert [line for line in runtime if line.startswith("COPY")] == [
        "COPY --from=builder /install/ /usr/local/"
    ]
    (entrypoint,) = (line for line in dockerfile if line.startswith("ENTRYPOINT "))
    assert json.loads(entrypoint.removeprefix("ENTRYPOINT ")) == [
        "sew",
        "rod",
        "serve",
        "--profile",
        "public",
    ]
