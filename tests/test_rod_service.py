import json
import os
import socket
import stat
from contextlib import ExitStack, closing, contextmanager
from dataclasses import replace
from http.client import HTTPConnection
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
from uuid import uuid4

import pytest
import yaml
from jsonschema import Draft202012Validator

from sew.providers import CredentialResolver, HttpResponse
from sew.kernel import PlannedUnit
from sew.kernel.contract import CONTRACT
from sew.cli import main
from sew.rod import credentials as rod_credentials
from sew.rod import desk as desk_module
from sew.rod.budget import BudgetContext
from sew.rod.config import load_config
from sew.rod.credentials import ALIASES
from sew.rod.desk import Desk
from sew.rod.drafts import ExpansionReply
from sew.rod.jobs import JobStore, encode, owner_id
from sew.rod.pipeline import _targets
from sew.rod.report import HTML_POLICY
from sew.rod.request import RodError
from sew.rod.runtime import LocalRun
from sew.rod.service import listener
from sew.topic.artifacts import sha256

ORIGIN = "https://desk.example"
ACKS = {"acknowledged_no_retention": True, "acknowledged_non_reproducible": True}
QUESTION = "Which standards describe museum lighting?"
TOPIC = {
    "topic": "museum-lighting",
    "title": "Museum lighting",
    "context": "Summarize public standards.",
    "keywords": ["lighting"],
}
OWNER = owner_id("single-user")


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
def config(tmp_path):
    def make(**rod):
        path = tmp_path / "desk.yaml"
        path.write_text(
            yaml.safe_dump(
                {
                    "rod": {
                        "listen": {"loopback_port": 0},
                        "allowed_origins": [ORIGIN],
                        **rod,
                    }
                }
            )
        )
        return load_config(
            {
                "SEW_CONFIG": str(path),
                "SEW_STATE_ROOT": str(tmp_path / "state"),
                "SEW_MODE": "standalone",
                **secret_env,
            }
        )

    secret_env = {"DESK_TEST_SECRET": uuid4().hex}
    return make, secret_env


def request(retention="standard", keys="byok"):
    return {
        "schema": "rod-request/v1",
        "kit": "general",
        "input": {"questions": [QUESTION]},
        "routes": ["endpoint"],
        "setups": ["xai-grok.research"],
        "diligence": "quick",
        "retention": retention,
        "keys": keys,
        "budget": {"max_usd": 5},
        "never_send": ["fixture confidentiality canary"],
    }


def response():
    return HttpResponse(
        200,
        {
            "output_text": "A published standard answers the question.",
            "usage": {
                "input_tokens": 11,
                "output_tokens": 7,
                "cost_in_usd_ticks": 1000,
            },
        },
        {"X-Zero-Data-Retention": "true"},
    )


class FakeTransport:
    def __init__(self, event=lambda: None, exception=None):
        self.calls = []
        self.event = event
        self.exception = exception

    def request(self, method, url, **request):
        self.event()
        self.calls.append((method, url, request))
        if self.exception:
            raise self.exception
        return response()


class Hooks:
    def __init__(self, events, admit=True):
        self.events = events
        self.accept = admit

    def admit(self, cap):
        self.events.append(("admit", cap))
        return self.accept

    def call_started(self, call):
        self.events.append(("start", call))

    def call_finished(self, call, cost):
        self.events.append(("finish", call, cost))

    def settle(self):
        self.events.append(("settle",))


class Queue:
    def __init__(self, **_kwargs):
        self.tasks = []

    def submit(self, func, *args):
        self.tasks.append((func, args))

    def drain(self):
        while self.tasks:
            func, args = self.tasks.pop(0)
            func(*args)

    def shutdown(self, *, wait, cancel_futures=False):
        self.tasks.clear()


def eventually(func, predicate):
    deadline = monotonic() + 4
    while True:
        result = func()
        if predicate(result):
            return result
        assert monotonic() < deadline, result
        sleep(0.01)


@contextmanager
def api(cfg, **kwargs):
    with ExitStack() as stack:
        server = listener(cfg, stack)
        server.config = cfg
        server.desk = desk = Desk(cfg, **kwargs)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()

        def call(method, path, body=None, headers=None):
            connection = (
                UnixConnection(cfg.socket)
                if cfg.socket
                else HTTPConnection(*server.server_address, timeout=3)
            )
            with closing(connection):
                if isinstance(body, dict):
                    body = json.dumps(body)
                connection.request(
                    method,
                    path,
                    body,
                    headers
                    if headers is not None
                    else {"Origin": ORIGIN, "Content-Type": "application/json"},
                )
                result = connection.getresponse()
                text = result.read().decode()
                return (
                    result.status,
                    result.headers,
                    json.loads(text)
                    if result.headers.get_content_type() == "application/json"
                    else text,
                )

        call.port = server.server_port
        try:
            yield call, desk
        finally:
            server.shutdown()
            thread.join()
            server.server_close()
            desk.close()


def test_startup_and_socket_permissions(config):
    make, env = config
    with pytest.raises(RodError, match="allowed_origins"):
        make(auth={"mode": "proxy-header+secret"}, allowed_origins=[])
    with pytest.raises(RodError, match="Unix socket"):
        make(auth={"mode": "proxy-header", "unknown_identity": "researcher"})
    for secret in (None, "", "é" * 15 + "x"):
        env.clear()
        if secret is not None:
            env["DESK_TEST_SECRET"] = secret
        with pytest.raises(RodError, match="32 UTF-8 bytes"):
            make(auth={"mode": "proxy-header+secret", "secret_env": "DESK_TEST_SECRET"})
    env["DESK_TEST_SECRET"] = "é" * 16
    assert (
        make(
            auth={"mode": "proxy-header+secret", "secret_env": "DESK_TEST_SECRET"}
        ).unknown_identity
        == "refuse"
    )
    with pytest.raises(RodError, match="canonical"):
        make(worker_classes={"agent": [{"class": "test", "vendor": "grok"}]})
    make(worker_classes={"agent": [{"class": "test", "vendor": "xai"}]})
    for row in (
        {"unknown": True},
        {"auth": {"unknown": True}},
        {"listen": {"host": "0.0.0.0"}},
        {"budgets": {"extra": 1}},
        {"worker_classes": {"extra": []}},
        {
            "worker_classes": {
                "agent": [{"class": "test", "vendor": "xai", "extra": True}]
            }
        },
    ):
        with pytest.raises(RodError, match="unknown keys"):
            make(**row)
    with TemporaryDirectory(prefix="rod-") as root:
        path = Path(root) / "desk.sock"
        with pytest.raises(RodError, match="TCP loopback"):
            make(listen={"socket": str(path)})
        cfg = make(listen={"socket": str(path)}, auth={"mode": "proxy-header"})
        with ExitStack() as stack:
            server = listener(cfg, stack)
            assert server.address_family == socket.AF_UNIX
            assert path.stat().st_uid == path.parent.stat().st_uid == os.geteuid()
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert not path.exists()
        path.parent.chmod(0o755)
        with ExitStack() as stack, pytest.raises(RodError, match="0700"):
            listener(cfg, stack)
    with ExitStack() as stack:
        server = listener(make(), stack)
        assert server.server_address[0] == "127.0.0.1"


@pytest.mark.parametrize("mode", ["single-user", "proxy-header", "proxy-header+secret"])
def test_every_write_enforces_csrf(config, mode):
    make, env = config
    with TemporaryDirectory(prefix="rod-") as root:
        options = (
            {"listen": {"socket": str(Path(root) / "desk.sock")}}
            if mode == "proxy-header"
            else {}
        )
        cfg = make(
            auth={
                "mode": mode,
                "secret_env": "DESK_TEST_SECRET",
                "unknown_identity": "researcher",
            },
            **options,
        )
        credentials = (
            {
                "Tailscale-User-Login": "owner",
                "X-Rod-Proxy-Secret": env["DESK_TEST_SECRET"],
            }
            if mode != "single-user"
            else {}
        )
        item = uuid4().hex
        writes = [
            ("POST", f"/v1/{route}")
            for route in (
                "topics",
                "keys/check",
                "options/evaluate",
                "plans",
                "runs",
                f"topics/{item}/questions",
                f"runs/{item}/cancel",
                f"runs/{item}/resume",
                f"runs/{item}/discard",
            )
        ]
        writes.extend(
            [
                ("PATCH", f"/v1/runs/{item}/sharing"),
                ("POST", "/v1/admin/users"),
                ("PATCH", "/v1/admin/users/someone"),
                ("PATCH", "/v1/admin/providers"),
                ("POST", "/v1/admin/zdr-attestations"),
                ("DELETE", "/v1/admin/zdr-attestations"),
                ("PATCH", "/v1/admin/models"),
            ]
        )
        transport = FakeTransport()
        with api(cfg, transport=transport) as (call, desk):
            for method, path in writes:
                for headers, status in (
                    ({"Content-Type": "application/json"}, 403),
                    (
                        {
                            "Content-Type": "application/json",
                            "Origin": "https://foreign.example",
                        },
                        403,
                    ),
                    (
                        {
                            "Content-Type": "application/json",
                            "Origin": ORIGIN,
                            "Sec-Fetch-Site": "cross-site",
                        },
                        403,
                    ),
                    (
                        {
                            "Content-Type": "application/x-www-form-urlencoded",
                            "Origin": ORIGIN,
                        },
                        415,
                    ),
                    (
                        {"Content-Type": "text/plain", "Sec-Fetch-Site": "same-origin"},
                        415,
                    ),
                ):
                    assert (
                        call(method, path, "{}", {**credentials, **headers})[0]
                        == status
                    )
            assert (
                call(
                    "POST",
                    "/v1/options/evaluate",
                    {"request": request()},
                    {
                        **credentials,
                        "Content-Type": "application/json",
                        "Sec-Fetch-Site": "same-origin",
                    },
                )[0]
                == 200
            )
            assert not desk.store.rows("jobs") and not desk.store.rows("topics")
            assert not transport.calls
            if mode == "proxy-header+secret":
                for wrong in (None, "", "é" * 32):
                    headers = {"Tailscale-User-Login": "owner"}
                    if wrong is not None:
                        headers["X-Rod-Proxy-Secret"] = wrong.encode()
                    assert call("GET", "/v1/catalog", headers=headers)[0] == 401


@pytest.mark.parametrize("retention", ["standard", "no_capture", "zdr"])
@pytest.mark.parametrize("error", [None, RuntimeError, TimeoutError])
def test_admission_and_provider_hooks_wrap_every_call(
    config, monkeypatch, retention, error
):
    make, _ = config
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)
    events = []
    transport = FakeTransport(
        lambda: events.append(("provider",)),
        error("sensitive fixture error") if error else None,
    )
    desk = Desk(make(), transport=transport)
    monkeypatch.setattr(desk.store, "budget_hooks", lambda *_: Hooks(events))
    try:
        result = desk.make_plan(OWNER, {"request": request(retention)})
        record = desk.launch(
            OWNER,
            {
                "confirm_token": result["confirm_token"],
                "byok": {"xai": uuid4().hex},
                **ACKS,
            },
        )
        assert record["state"] == "queued"
        assert events == [("admit", 5)]
        desk._executor.drain()
        held = error is not None and retention == "standard"
        current = desk.run(OWNER, record["id"], None)
        assert current["state"] == (
            "held" if held else "failed" if error else "succeeded"
        )
        if held:
            assert current["reason"] == "collection_temporarily_unavailable"
            entries = events[1:]
        else:
            assert events[-1] == ("settle",)
            entries = events[1:-1]
        assert len(entries) == 3 * len(transport.calls)
        seen = set()
        for start, provider, finish in zip(
            entries[::3], entries[1::3], entries[2::3], strict=True
        ):
            assert (
                start[0] == "start"
                and provider == ("provider",)
                and finish[:2] == ("finish", start[1])
            )
            assert start[1] not in seen
            seen.add(start[1])
            if error:
                assert finish[2] == "unknown"
    finally:
        desk.close()


@pytest.mark.parametrize("retention", ["standard", "no_capture", "zdr"])
@pytest.mark.parametrize("error", [None, RuntimeError, TimeoutError])
def test_expansion_hooks(config, monkeypatch, retention, error):
    make, _ = config
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)
    events = []

    def model(_call):
        events.append(("provider",))
        if error:
            raise error("private model diagnostic")
        return ExpansionReply({"questions": [QUESTION]}, {"input": 60, "output": 10})

    desk = Desk(make(), expander=model)
    monkeypatch.setattr(desk.store, "budget_hooks", lambda *_: Hooks(events))
    try:
        record = desk.create_topic(
            OWNER,
            {
                "topic": TOPIC,
                "retention": retention,
                "keys": "byok",
                "byok": {"openai": uuid4().hex},
                "zdr_self_attested": ["openai"],
                **ACKS,
            },
        )
        assert record["state"] == "expanding"
        assert events == [("admit", 0.25)]
        assert not desk._executor.tasks
        desk._expansions.drain()
        _, started, sent, finished, settled = events
        assert (
            started[0] == "start"
            and sent == ("provider",)
            and finished[:2] == ("finish", started[1])
            and settled == ("settle",)
        )
        assert finished[2] == "unknown" if error else finished[2] > 0
        final = desk.topic(OWNER, record["id"], None)
        assert final["reason"] == ("expansion_failed" if error else None)
    finally:
        desk.close()


@pytest.mark.parametrize("retention", ["no_capture", "zdr"])
@pytest.mark.parametrize("removal", ["discard", "expiry"])
def test_api_plan_confirmation_and_private_reports(
    config, tmp_path, retention, removal
):
    make, env = config
    cfg = make(
        auth={
            "mode": "proxy-header+secret",
            "secret_env": "DESK_TEST_SECRET",
            "unknown_identity": "researcher",
        }
    )
    transport = FakeTransport()
    secret = uuid4().hex
    headers = {
        "Origin": ORIGIN,
        "Content-Type": "application/json",
        "Tailscale-User-Login": "owner",
        "X-Rod-Proxy-Secret": env["DESK_TEST_SECRET"],
    }
    with api(cfg, transport=transport) as (call, desk):
        clock = [0]
        desk.store.artifacts._clock = lambda: clock[0]

        def client(method, path, body=None, **extra):
            return call(method, path, body, {**headers, **extra})

        assert call("GET", "/healthz")[2] == {"ok": True}
        assert "general" in client("GET", "/v1/catalog")[2]["kits"]
        assert client("POST", "/v1/keys/check", {"provider": "xai", "key": secret})[
            2
        ] == {"ok": True, "reason": "accepted"}
        before = len(transport.calls)
        snapshot = {
            path: path.read_bytes()
            for path in desk.store.root.rglob("*")
            if path.is_file()
        }
        assert client("POST", "/v1/options/evaluate", {"request": request(retention)})[
            2
        ]["available"]
        draft = {**request(), "setups": [], "input": {"questions": [""]}}
        evaluated = client("POST", "/v1/options/evaluate", {"request": draft})[2]
        assert not evaluated["input"]["available"] and evaluated["setups"]
        assert snapshot == {
            path: path.read_bytes()
            for path in desk.store.root.rglob("*")
            if path.is_file()
        }
        status, _, planned = client(
            "POST", "/v1/plans", {"request": request(retention)}
        )
        assert status == 201 and planned["estimate"] == planned["plan"]["estimate"]
        launch = {"confirm_token": planned["confirm_token"], "byok": {"xai": secret}}
        for ack in (
            {},
            {"acknowledged_no_retention": True},
            {**ACKS, "acknowledged_non_reproducible": 1},
        ):
            assert client("POST", "/v1/runs", {**launch, **ack})[0] == 400
        assert (
            client(
                "POST",
                "/v1/runs",
                {**launch, **ACKS, "plan": {**planned["plan"], "kit": "changed"}},
            )[0]
            == 409
        )
        assert (
            client(
                "POST",
                "/v1/runs",
                {**launch, **ACKS},
                **{"Tailscale-User-Login": "other"},
            )[0]
            == 409
        )
        assert not desk.store.rows("jobs") and len(transport.calls) == before
        status, _, launched = client(
            "POST", "/v1/runs", {**launch, **ACKS, "plan": planned["plan"]}
        )
        assert status == 202
        assert client("POST", "/v1/runs", {**launch, **ACKS})[0] == 409
        path = f"/v1/runs/{launched['id']}"
        result = eventually(
            lambda: client("GET", path),
            lambda reply: reply[2]["state"] in {"failed", "succeeded"},
        )
        assert (
            result[2]["state"] == "succeeded"
            and result[1]["Cache-Control"] == "no-store"
        )
        assert result[2]["pool_cost"] == [] and result[2]["spend_usd"] > 0
        for denied in (path, path + "/report", "/v1/runs"):
            for fetch in ("same-site", "cross-site"):
                status, response_headers, _ = client(
                    "GET", denied, **{"Sec-Fetch-Site": fetch}
                )
                assert status == 403 and response_headers["Cache-Control"] == "no-store"
        assert client("GET", path, **{"Tailscale-User-Login": "other"})[0] == 404
        assert (
            client("GET", path + "/report", **{"Tailscale-User-Login": "other"})[0]
            == 404
        )
        listed = client("GET", "/v1/runs")[2]["runs"]
        assert len(listed) == 1
        # Per-call rows stay on the single-run route, out of the listing.
        assert result[2]["receipt"]["calls"] and "calls" not in listed[0]["receipt"]
        assert client("GET", path + "/evidence")[0] == 404
        assert client("PATCH", path + "/sharing", {"sharing": "team"})[0] == 400
        bundle = client("GET", path + "/report?format=bundle")[2]
        assert bundle.pop("expires_in_ms") == 3_600_000
        assert bundle["json"]["receipt"] == result[2]["receipt"]
        card = bundle["json"]["grade_card"]
        assert card["evidence"] == {
            "reproducible": False,
            "reason": retention,
            "manifest_digest": None,
            "captured_pages": None,
            "pack_available": False,
        }
        assert bool(card["zdr_basis"]) == (retention == "zdr")
        assert card["zdr_basis"] == bundle["json"]["cost_receipt"]["zdr_basis"]
        assert "cannot be reproduced" in bundle["md"]
        assert "cannot be reproduced" in bundle["html"]
        clock[0] = 3599.5
        live_bundle = {**bundle, "expires_in_ms": 500}
        for kind in ("md", "json", "html", "bundle"):
            url = path + f"/report?format={kind}"
            status, response_headers, value = client("GET", url)
            assert status == 200
            assert response_headers["Cache-Control"] == "no-store"
            assert value == (live_bundle if kind == "bundle" else bundle[kind])
            if kind == "html":
                assert response_headers["Content-Security-Policy"] == HTML_POLICY
            assert client("GET", url, **{"Sec-Fetch-Site": "cross-site"})[0] == 403
        assert client("GET", path + "/report?format=bundle")[2] == live_bundle
        if removal == "discard":
            assert client("POST", path + "/discard", {})[0] == 200
        else:
            clock[0] = 3600
        for kind in ("md", "json", "html", "bundle"):
            assert client("GET", path + f"/report?format={kind}")[0] == 404
    for artifact in (tmp_path / "state").rglob("*"):
        if artifact.is_file():
            for canary in (QUESTION, secret, "fixture confidentiality canary"):
                assert canary.encode() not in artifact.read_bytes()


def test_run_admission_replays_after_response_loss(config):
    make, env = config
    cfg = make(
        auth={
            "mode": "proxy-header+secret",
            "secret_env": "DESK_TEST_SECRET",
            "unknown_identity": "researcher",
        }
    )
    headers = {
        "Origin": ORIGIN,
        "Content-Type": "application/json",
        "Tailscale-User-Login": "owner",
        "X-Rod-Proxy-Secret": env["DESK_TEST_SECRET"],
    }
    with api(cfg, transport=FakeTransport()) as (call, desk):
        status, _, planned = call("POST", "/v1/plans", {"request": request()}, headers)
        assert status == 201
        admission = {
            "confirm_token": planned["confirm_token"],
            "idempotency_key": uuid4().hex,
        }
        # The client retries without the original key material after admission.
        status, _, first = call(
            "POST", "/v1/runs", {**admission, "byok": {"xai": uuid4().hex}}, headers
        )
        assert status == 202
        status, _, replay = call("POST", "/v1/runs", admission, headers)
        assert status == 202 and replay["id"] == first["id"]
        recovery = "/v1/runs/recover"
        other = {**headers, "Tailscale-User-Login": "other"}
        assert call("POST", "/v1/runs", admission, other)[0] == 409
        assert call("POST", recovery, admission, other)[2] == {"run": None}
        status, _, recovered = call("POST", recovery, admission, headers)
        assert status == 200 and recovered["run"]["id"] == first["id"]

        status, _, pending = call("POST", "/v1/plans", {"request": request()}, headers)
        assert status == 201
        unadmitted = {**admission, "confirm_token": pending["confirm_token"]}
        for _ in range(2):
            status, _, result = call("POST", recovery, unadmitted, headers)
            assert status == 200 and result == {"run": None}
        # Recovery won the race against a delayed launch request.
        assert call("POST", "/v1/runs", unadmitted, headers)[0] == 409
        assert len(desk.store.rows("jobs")) == 1
        with desk.store.lock:
            assert desk.store.db.execute(
                "SELECT id FROM budget_operations WHERE operation = 'run'"
            ).fetchall() == [(first["id"],)]


def test_topic_admission_replays_only_for_the_same_owner(config, monkeypatch):
    make, env = config
    cfg = make(
        auth={
            "mode": "proxy-header+secret",
            "secret_env": "DESK_TEST_SECRET",
            "unknown_identity": "researcher",
        }
    )
    headers = {
        "Origin": ORIGIN,
        "Content-Type": "application/json",
        "Tailscale-User-Login": "owner",
        "X-Rod-Proxy-Secret": env["DESK_TEST_SECRET"],
    }
    calls = []

    def expand(topic):
        calls.append(topic)
        return ExpansionReply({"questions": [QUESTION]})

    with api(cfg, expander=expand, transport=FakeTransport()) as (call, desk):
        body = {"topic": TOPIC, "idempotency_key": uuid4().hex}
        parsing, release = Event(), Event()
        parse = desk_module._topic

        def paused_topic(value):
            if not parsing.is_set():
                parsing.set()
                assert release.wait(5)
            return parse(value)

        monkeypatch.setattr(desk_module, "_topic", paused_topic)
        first = []
        in_flight = Thread(
            target=lambda: first.append(call("POST", "/v1/topics", body, headers))
        )
        in_flight.start()
        try:
            assert parsing.wait(5)
            assert call("GET", "/v1/runs", headers=headers)[0] == 200
            status, _, admitted = call("POST", "/v1/topics", body, headers)
        finally:
            release.set()
            in_flight.join(5)
        assert not in_flight.is_alive()
        assert status == 202
        assert first[0][0] == 202 and first[0][2]["id"] == admitted["id"]
        status, _, replay = call("POST", "/v1/topics", body, headers)
        assert status == 202 and replay["id"] == admitted["id"]
        other = {**headers, "Tailscale-User-Login": "other"}
        status, _, distinct = call("POST", "/v1/topics", body, other)
        assert status == 202 and distinct["id"] != admitted["id"]
        for record, who in ((admitted, headers), (distinct, other)):
            eventually(
                lambda: call("GET", f"/v1/topics/{record['id']}", headers=who),
                lambda reply: reply[2]["state"] == "awaiting_review",
            )
        assert len(calls) == len(desk.store.rows("topics")) == 2


def test_frozen_topic_revision_and_private_visibility(config):
    make, env = config
    cfg = make(
        auth={
            "mode": "proxy-header+secret",
            "secret_env": "DESK_TEST_SECRET",
            "unknown_identity": "researcher",
        }
    )
    headers = {
        "Origin": ORIGIN,
        "Content-Type": "application/json",
        "Tailscale-User-Login": "owner",
        "X-Rod-Proxy-Secret": env["DESK_TEST_SECRET"],
    }
    with api(
        cfg,
        expander=lambda _: ExpansionReply({"questions": [QUESTION]}),
        transport=FakeTransport(),
    ) as (call, desk):
        expansion = {
            "topic": TOPIC,
            "retention": "no_capture",
            "keys": "byok",
            "byok": {"openai": uuid4().hex},
        }
        assert call("POST", "/v1/topics", expansion, headers)[0] == 400
        status, _, draft = call("POST", "/v1/topics", {**expansion, **ACKS}, headers)
        assert status == 202 and draft["state"] == "expanding"
        identifier = draft["id"]
        path = f"/v1/topics/{identifier}"
        work = {**request("no_capture"), "input": {"topic_draft": identifier}}
        assert call("POST", "/v1/plans", {"request": work}, headers)[0] == 400
        eventually(
            lambda: call("GET", path, headers=headers),
            lambda reply: reply[2]["state"] == "awaiting_review",
        )
        assert (
            call("GET", path, headers={**headers, "Tailscale-User-Login": "other"})[0]
            == 404
        )
        for fetch in ("same-site", "cross-site"):
            assert (
                call("GET", path, headers={**headers, "Sec-Fetch-Site": fetch})[0]
                == 403
            )
        frozen = call("POST", path + "/questions", {}, headers)[2]
        assert frozen["state"] == "frozen"
        status, _, plan = call("POST", "/v1/plans", {"request": work}, headers)
        assert (
            status == 201
            and plan["plan"]["frozen_set"]["questions"][0]["text"] == QUESTION
        )
        revised_questions = ["What changed in the revised standard?"]
        status, _, revised = call(
            "POST",
            path + "/questions",
            {"questions": revised_questions, "expected_revision": frozen["revision"]},
            headers,
        )
        assert status == 200
        status, _, _ = call(
            "POST",
            path + "/questions",
            {"questions": [QUESTION], "expected_revision": frozen["revision"]},
            headers,
        )
        assert status == 409
        _, _, current = call("GET", path, headers=headers)
        assert current["revision"] == revised["revision"]
        assert [item["text"] for item in current["frozen_set"]["questions"]] == revised_questions
        assert (
            call(
                "POST",
                "/v1/runs",
                {"confirm_token": plan["confirm_token"], **ACKS},
                headers,
            )[0]
            == 409
        )
        assert not desk.store.rows("jobs")


def test_budget_refusal_cancel_and_kernel_hold(config, monkeypatch):
    make, _ = config
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)
    events = []

    class Kernel:
        def describe(self, app):
            return {
                "contract": CONTRACT,
                "kernel": {"name": "fixture", "version": "1"},
                "limits": {"max_inflight": 1},
            }

        def submit(self, unit, bundle):
            return {
                "status": "held",
                "unit_id": unit["unit_id"],
                "attempt": 1,
                "reason": "provider_quota_exhausted",
                "retry_at": None,
            }

        def cancel(self, app, unit):
            events.append(("unit_cancel", unit))
            return {"status": "cancelled"}

    def pipeline(control, _plan, _byok):
        observe = control._unit_state

        def cancel_on_hold(state, stage):
            observe(state, stage)
            assert control.record()["state"] == "held"
            assert control.record()["reason"] == "provider_quota_exhausted"
            assert control.record()["retry_at"] is None
            desk.cancel(OWNER, control.id)

        control._unit_state = cancel_on_hold
        unit = PlannedUnit(
            {"app": "searchlight", "unit_id": "fixture"},
            control.run_dir,
            control.run_dir,
        )
        control.run_units("searchlight", [unit], stage="collecting")
        pytest.fail("Started a call after cancellation")

    desk = Desk(make(), pipeline=pipeline, kernel=Kernel())
    try:
        planned = desk.make_plan(OWNER, {"request": request()})
        launch = {
            "confirm_token": planned["confirm_token"],
            "byok": {"xai": uuid4().hex},
        }
        monkeypatch.setattr(desk.store, "budget_context", lambda _: BudgetContext(4, 5))
        assert not desk.evaluate(OWNER, {"request": request()})["available"]
        with pytest.raises(RodError, match="per-run cap"):
            desk.launch(OWNER, launch)
        monkeypatch.setattr(desk.store, "budget_context", lambda _: None)
        monkeypatch.setattr(desk.store, "budget_hooks", lambda *_: Hooks(events, False))
        with pytest.raises(RodError, match="did not admit"):
            desk.launch(OWNER, launch)
        with pytest.raises(RodError, match="did not admit"):
            desk.create_topic(OWNER, {"topic": TOPIC})
        assert (
            not desk._executor.tasks
            and not desk.store.rows("jobs")
            and not desk.store.rows("topics")
        )
        events.clear()
        monkeypatch.setattr(desk.store, "budget_hooks", lambda *_: Hooks(events))
        record = desk.launch(OWNER, launch)
        assert desk.cancel(OWNER, record["id"])["state"] == "cancelled"
        desk._executor.drain()
        assert events == [("admit", 5), ("settle",)]
        planned = desk.make_plan(OWNER, {"request": request()})
        record = desk.launch(
            OWNER, {**launch, "confirm_token": planned["confirm_token"]}
        )
        desk._executor.drain()
        assert desk.run(OWNER, record["id"], None)["state"] == "cancelled"
        assert events[-2:] == [("settle",), ("unit_cancel", "fixture")]
    finally:
        desk.close()


def test_restart_host_byok_and_private(config, monkeypatch):
    make, _ = config
    cfg = make()
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)
    key = uuid4().hex
    calls = []

    def pipeline(control, document, byok):
        calls.append((control.id, document["keys"], bool(byok)))
        return {"md": "fixture", "html": "fixture", "json": {}}

    with_restart = []
    first = Desk(cfg, pipeline=pipeline)
    try:
        for mode, retention in (
            ("host", "standard"),
            ("byok", "standard"),
            ("byok", "no_capture"),
            ("byok", "zdr"),
        ):
            planned = first.make_plan(OWNER, {"request": request(retention, mode)})
            record = first.launch(
                OWNER,
                {
                    "confirm_token": planned["confirm_token"],
                    "byok": {"xai": key} if mode == "byok" else {},
                    **ACKS,
                },
            )
            with_restart.append(record["id"])
    finally:
        first.close()
    assert not calls
    second = Desk(cfg, pipeline=pipeline)
    try:
        host, byok, *private = with_restart
        second._executor.drain()
        assert second.run(OWNER, host, None)["state"] == "succeeded"
        with monkeypatch.context() as patch:
            def load_policy(_desk):
                pytest.fail("Held-run status must use the base setup catalog")

            patch.setattr(Desk, "deployment", property(load_policy))
            held = second.run(OWNER, byok, None)
            assert held["reason"] == "keys_required"
            assert held["can_write"] is True
            assert held["key_providers"] == ["xai"]
            patch.setattr(
                second, "config", replace(cfg, deployment=replace(cfg.deployment, setups={}))
            )
            unavailable = second.run(OWNER, byok, None)
            assert unavailable["reason"] == held["reason"]
            assert unavailable["receipt"] == held["receipt"]
            assert unavailable["can_write"] is True
            assert "no longer available" in unavailable["resume_unavailable"]
            assert "key_providers" not in unavailable
        assert all(
            second.run(OWNER, identifier, None)["reason"] == "not_resumable"
            for identifier in private
        )
        second.resume(OWNER, byok, {"byok": {"xai": key}})
        second._executor.drain()
        assert second.run(OWNER, byok, None)["state"] == "succeeded"
        assert calls == [(host, "host", False), (byok, "byok", True)]
        current = second.share(OWNER, host, {"sharing": "team"})
        assert current["sharing"] == "team"
        assert second.report(owner_id("different"), host, None)["md"] == "fixture"
        for identifier in with_restart:
            assert (
                stat.S_IMODE(second.store.run_dir(identifier).stat().st_mode) == 0o700
            )
        for path in second.store.root.rglob("*"):
            if path.is_file():
                assert key.encode() not in path.read_bytes()
    finally:
        second.close()


class UnixConnection(HTTPConnection):
    def __init__(self, path, timeout=15):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(self.path))


def _two_setups(cfg):
    setup = cfg.deployment.setups["xai-grok.research"]
    second = "xai-grok.fixture"
    profile = replace(setup.profile, arm_id=second)
    general = cfg.deployment.kits["general"]
    deployment = replace(
        cfg.deployment,
        kits={
            **cfg.deployment.kits,
            "general": replace(general, setups=general.setups | {second}),
        },
        setups={**cfg.deployment.setups, second: replace(setup, profile=profile)},
    )
    return replace(cfg, deployment=deployment), ["xai-grok.research", second]


@pytest.mark.parametrize(
    "outcome",
    [
        "resume",
        "expire-on-resume",
        "expire-on-restart",
        "refused",
        "empty",
        "temporarily_unavailable",
    ],
)
def test_collection_preserves_earlier_cell(config, monkeypatch, outcome):
    make, _ = config
    cfg, setups = _two_setups(make())
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)
    monkeypatch.setattr(
        "sew.rod.credentials.CredentialResolver.resolve",
        lambda *_: ("fixture-host-key", "fixture"),
    )
    events = []

    class Provider(FakeTransport):
        def request(self, method, url, **kwargs):
            result = super().request(method, url, **kwargs)
            if len(self.calls) != 2:
                return result
            if outcome == "refused":
                return HttpResponse(403, {})
            if outcome == "empty":
                return HttpResponse(200, {"output_text": ""})
            return HttpResponse(503, {})

    sent = Provider()
    desk = Desk(cfg, transport=sent)
    monkeypatch.setattr(desk.store, "budget_hooks", lambda *_: Hooks(events))
    try:
        work = {
            **request(keys="host"),
            "diligence": "cited",
            "setups": setups,
            "budget": {"max_usd": 12},
        }
        if outcome == "temporarily_unavailable":
            work["retention"] = "no_capture"
        planned = desk.make_plan(OWNER, {"request": work})
        identifier = desk.launch(
            OWNER, {"confirm_token": planned["confirm_token"], **ACKS}
        )["id"]
        desk._executor.drain()
        record = desk.run(OWNER, identifier, None)
        assert len(sent.calls) == 2
        if outcome in {"refused", "empty", "temporarily_unavailable"}:
            assert record["state"] == "succeeded", record
            report = desk.report(OWNER, identifier, None)
            assert any(
                q.get("collection_status") == outcome
                for q in report["json"]["questions"]
            )
            assert f"Collection skipped: {outcome.replace('_', ' ')}" in report["md"]
            return
        assert (record["state"], record["reason"]) == (
            "held",
            "collection_temporarily_unavailable",
        )
        assert events[-1][0] == "finish" and events[-1][-1] == "unknown"
        if outcome == "expire-on-resume":
            monkeypatch.setattr(desk_module, "seconds_until_deadline", lambda *_: -1)
            with pytest.raises(desk_module.Refusal, match="deadline_exceeded"):
                desk.resume(OWNER, identifier, {})
            assert events[-1] == ("settle",)
        else:
            desk.close()
            if outcome == "expire-on-restart":
                monkeypatch.setattr(
                    desk_module, "seconds_until_deadline", lambda *_: -1
                )
            desk = Desk(cfg, transport=sent)
        if outcome != "resume":
            record = desk.run(OWNER, identifier, None)
            assert (record["state"], record["reason"]) == (
                "failed",
                "deadline_exceeded",
            )
            assert len(sent.calls) == 2
            return
        assert desk.run(OWNER, identifier, None)["reason"] == record["reason"]
        desk.resume(OWNER, identifier, {})
        desk._executor.drain()
        assert desk.run(OWNER, identifier, None)["state"] == "succeeded"
        assert len(sent.calls) == 3
    finally:
        desk.close()


def test_host_restart_reuses_completed_cells(config, monkeypatch):
    make, _ = config
    cfg, setups = _two_setups(make())
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)
    monkeypatch.setattr(
        "sew.rod.credentials.CredentialResolver.resolve",
        lambda *_: ("fixture-host-key", "fixture"),
    )
    work = {
        **request(keys="host"),
        "diligence": "cited",
        "setups": setups,
        "budget": {"max_usd": 12},
    }
    sent = FakeTransport()
    initial = Desk(cfg, transport=sent)
    original = initial.pipeline

    def stop_after_checkpoint(control, document, byok):
        progress = control.progress

        def interrupt(stage, done, total):
            progress(stage, done, total)
            if (stage, done) == ("collect", 1):
                control.stopping.set()

        control.progress = interrupt
        return original(control, document, byok)

    initial.pipeline = stop_after_checkpoint
    try:
        planned = initial.make_plan(OWNER, {"request": work})
        record = initial.launch(OWNER, {"confirm_token": planned["confirm_token"]})
        initial._executor.drain()
        assert len(sent.calls) == 1
        assert initial.run(OWNER, record["id"], None)["state"] == "collecting"
    finally:
        initial.close()
    restarted = Desk(cfg, transport=sent)
    try:
        restarted._executor.drain()
        assert len(sent.calls) == 2
        assert restarted.run(OWNER, record["id"], None)["state"] == "succeeded"
    finally:
        restarted.close()


def test_cli_launch_uses_same_confirmation_and_acknowledgements(
    config, monkeypatch, tmp_path, capsys
):
    make, _ = config
    cfg = make()
    key = uuid4().hex
    monkeypatch.setattr("sew.rod.cli.getpass.getpass", lambda _prompt: key)
    with api(cfg, transport=FakeTransport()) as (call, desk):
        monkeypatch.setattr(
            "sew.rod.config.load_config", lambda: replace(cfg, port=live_port)
        )
        # The configured test listener uses port 0, so use its assigned address.
        live_port = call.port
        planned = call("POST", "/v1/plans", {"request": request("no_capture")})[2]
        file = tmp_path / "plan.json"
        file.write_text(json.dumps(planned["plan"]))
        argv = [
            "rod",
            "run",
            "--plan",
            str(file),
            "--confirm",
            planned["confirm_token"],
        ]
        assert main(argv) == 2
        assert not desk.store.rows("jobs")
        assert "Both acknowledgements" in capsys.readouterr().err
        assert main([*argv, "--ack-no-retention", "--ack-non-reproducible"]) == 0
        got = capsys.readouterr().out
        assert key not in got
        assert json.loads(got)["state"] == "queued"


@pytest.mark.parametrize(
    ("retention", "outages", "outage_stage"),
    [
        ("standard", 1, "extract"),
        ("standard", 3, "extract"),
        ("standard", 3, "rubric"),
        ("no_capture", 1, "extract"),
    ],
)
def test_publication_pipeline_uses_existing_grading_and_evidence(
    config, monkeypatch, retention, outages, outage_stage
):
    make, _ = config
    cfg, setups = _two_setups(make())
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)
    fixture = json.loads(
        (
            Path(__file__).parent / "fixtures/insight-answers/xai-responses.json"
        ).read_bytes()
    )
    page_url = "https://example.org/capacity"
    passage = " ".join(
        f"Buffer {index} has a dedicated maintenance schedule for the published test configuration."
        for index in range(180)
    )
    fixture["output"][1]["content"][0]["text"] = f"{passage} {page_url}"
    monkeypatch.setattr(LocalRun, "_sleep", lambda *_: None)
    fact = "A new buffer holds 32 entries."
    monkeypatch.setattr(
        "sew.rod.runtime.capture_page",
        lambda url, **_: {"status": "captured", "text": fact, "resolved_url": url},
    )

    class Models:
        malformed = set()
        collection_calls = 0
        outages_remaining = outages
        inventory_limits = []
        inventory_timeouts = []

        def request(self, method, url, *, json_body, timeout_seconds, **_):
            if "api.x.ai" in url:
                self.collection_calls += 1
                return HttpResponse(
                    200, {**fixture, "usage": {"cost_in_usd_ticks": 1000}}
                )
            payload = json.loads(json_body["messages"][0]["content"])
            contract = payload["response_contract"]
            if key := next(iter(contract)):
                if key == "claims":
                    if (
                        outage_stage == "extract"
                        and "report" not in payload
                        and self.outages_remaining
                    ):
                        self.outages_remaining -= 1
                        if retention == "no_capture":
                            raise TimeoutError
                        return HttpResponse(429, {})
                    reply = {
                        "claims": [
                            {
                                "text": payload["report"]["brief"].rsplit(" [1]", 1)[0],
                                "quote": payload["report"]["brief"],
                                "sources": [1],
                            }
                        ]
                        if "report" in payload
                        else [
                            {
                                "text": fact,
                                "source": payload["sources"].index(
                                    next(
                                        row
                                        for row in payload["sources"]
                                        if row["url"] == page_url
                                    )
                                )
                                + 1,
                            }
                        ]
                    }
                elif key in {"supported", "present"}:
                    if (
                        key == "supported"
                        and outage_stage == "rubric"
                        and self.inventory_limits
                        and self.outages_remaining
                    ):
                        self.outages_remaining -= 1
                        return HttpResponse(503, {})
                    reply = {key: dict.fromkeys(contract[key], 1)}
                elif key == "value":
                    reply = {
                        key: {
                            label: {"score": 3, "reason": "Useful detail"}
                            for label in contract[key]
                        }
                    }
                elif key == "answer":
                    marker = next(iter(payload["claims"]))
                    reply = {
                        "answer": [
                            f"{fact} [c:{marker}]",
                            f"The capacity is 32 entries. [c:{marker}]",
                        ],
                        "gaps": [],
                        "for_an_expert": [],
                    }
                elif key == "label":
                    reply = {"label": "supported", "reason": "Matches the evidence."}
                elif key == "dimensions":
                    reply = {
                        key: {
                            label: {
                                "preference": "tie",
                                "reason": "Comparable reports.",
                            }
                            for label in contract[key]
                        }
                    }
                else:
                    pytest.fail(f"Unexpected contract {key}")
            text = json.dumps(reply)
            truncated = False
            if key == "claims" and "report" in payload:
                limit = (
                    json_body.get("max_tokens") or json_body["max_completion_tokens"]
                )
                self.inventory_limits.append(limit)
                self.inventory_timeouts.append(timeout_seconds)
                # Approximate a provider's output budget with whitespace tokens.
                words = text.split()
                assert len(words) > 2048
                tokens_per_word = 4 if len(self.inventory_limits) == 1 else 1
                if len(words) * tokens_per_word > limit:
                    truncated = True
                    text = " ".join(words[: limit // tokens_per_word])
            if key in {"claims", "answer"} and key not in self.malformed:
                self.malformed.add(key)
                text = "Unstructured reply" if key == "claims" else "[]"
            return HttpResponse(
                200,
                {
                    "content": [{"type": "text", "text": text}],
                    "stop_reason": "max_tokens" if truncated else "end_turn",
                    "choices": [
                        {
                            "message": {"content": text},
                            "finish_reason": "length" if truncated else "stop",
                        }
                    ],
                    "usage": {
                        "input_tokens": 12,
                        "output_tokens": 9,
                        "prompt_tokens": 12,
                        "completion_tokens": 9,
                    },
                },
            )

    models = Models()
    desk = Desk(cfg, transport=models)
    try:
        work = {
            **request(retention),
            "diligence": "verified",
            "setups": setups,
            "publication_grade": True,
            "budget": {"max_usd": 40},
        }
        planned = desk.make_plan(OWNER, {"request": work})

        def fresh_keys():
            return {vendor: uuid4().hex for vendor in ("xai", "anthropic", "openai")}

        record = desk.launch(
            OWNER,
            {"confirm_token": planned["confirm_token"], "byok": fresh_keys(), **ACKS},
        )
        identifier = record["id"]
        desk._executor.drain()
        if outages == 3:
            held = desk.run(OWNER, identifier, None)
            assert (held["state"], held["reason"]) == (
                "held",
                "model_temporarily_unavailable",
            )
            if outage_stage == "extract":
                assert held["accounting"]["model_calls"] == 3
            else:
                assert held["accounting"]["model_calls"] > 3
            desk.close()
            desk = Desk(cfg, transport=models)
            assert desk.run(OWNER, identifier, None)["reason"] == "keys_required"
            desk.resume(OWNER, identifier, {"byok": fresh_keys()})
            desk._executor.drain()
        current = desk.run(OWNER, identifier, None)
        assert current["state"] == "succeeded", current
        assert models.collection_calls == 2
        assert models.outages_remaining == 0
        initial, expanded, other_report = models.inventory_limits
        assert initial == other_report > 6000
        assert expanded == 2 * initial
        assert models.inventory_timeouts == [300, 300, 300]
        report = desk.report(OWNER, record["id"], None)["json"]
        assert models.malformed == {"claims", "answer"}
        assert report["briefs"][0]["answer"]
        schema = json.loads(
            files("sew.rod").joinpath("rod-report-v1.schema.json").read_bytes()
        )
        Draft202012Validator(schema).validate(report)
        card = report["grade_card"]
        assert card["diligence_reached"] == "verified"
        assert card["claims"]["page_verified"] == 2
        rubric = card["rubric"]
        assert rubric["version"] == "report-quality-v1"
        assert all(
            judge["faithfulness"]["cited"] == 1
            for row in rubric["rows"]
            for judge in row["judges"].values()
        )
        assert set(rubric["judges"].values()) == {"anthropic", "openai"}
        assert rubric["binary_agreement"]["coverage"]["exact_agreement"] == 1
        calls = report["cost_receipt"]["calls"]
        assert {"collection", "extraction", "verification", "brief", "judge"} <= {
            call["role"] for call in calls
        }
        assert (
            len(calls) == current["accounting"]["model_calls"] + models.collection_calls
        )
        assert report["cost_receipt"]["model_list"]["known_usd"] > 0
        if retention == "standard":
            evidence = desk.evidence(OWNER, record["id"], None)
            page = evidence["pages"][0]
            assert page["url"] == page_url
            assert page["sha256"] == sha256(encode(page["page"]).encode("utf-8"))
            assert evidence["manifest"]["pages"] == [
                {"url": page_url, "sha256": page["sha256"]}
            ]
            assert card["evidence"]["manifest_digest"] == sha256(
                encode(evidence["manifest"]).encode("utf-8")
            )
            assert card["evidence"]["pack_available"]
        else:
            assert not card["evidence"]["pack_available"]
            with pytest.raises(desk_module.Refusal, match="Not found"):
                desk.evidence(OWNER, record["id"], None)
            assert {p.name for p in desk.store.run_dir(record["id"]).iterdir()} == {
                "receipt.json"
            }
    finally:
        desk.close()


def test_tcp_host_allowlist(config):
    make, _ = config
    with api(make(), transport=FakeTransport()) as (call, _):
        assert call("GET", "/v1/runs")[0] == 200
        assert call("GET", "/v1/runs", headers={"Host": "desk.example"})[0] == 200
        plan = call("POST", "/v1/plans", {"request": request("no_capture")})[2]
        run = call(
            "POST",
            "/v1/runs",
            {
                "confirm_token": plan["confirm_token"],
                "byok": {"xai": uuid4().hex},
                **ACKS,
            },
        )[2]
        report = f"/v1/runs/{run['id']}/report"
        eventually(lambda: call("GET", report), lambda result: result[0] == 200)
        headers = {
            "Host": "untrusted.example",
            "Origin": ORIGIN,
            "Content-Type": "application/json",
        }
        for path in ("/v1/runs", report, f"/v1/topics/{uuid4().hex}"):
            assert call("GET", path, headers=headers)[0] == 403
        assert call("POST", "/v1/topics", {"topic": TOPIC}, headers)[0] == 403


def test_cli_expansion_state_can_open_desk(config, monkeypatch, tmp_path):
    make, _ = config
    cfg = make()
    root = cfg.host.state_root("sew")
    monkeypatch.setenv("SEW_STATE_ROOT", str(root))
    monkeypatch.setenv("SEW_MODE", "standalone")
    monkeypatch.setattr(
        "sew.rod.cli._direct_expansion",
        lambda _: ExpansionReply(
            {"questions": [QUESTION]}, {"input": 60, "output": 10}
        ),
    )
    monkeypatch.setenv("OPENAI_API_KEY", uuid4().hex)
    topic = tmp_path / "topic.yaml"
    topic.write_text(yaml.safe_dump(TOPIC))
    mask = os.umask(0o022)
    try:
        assert main(["rod", "expand", "--topic", str(topic)]) == 0
    finally:
        os.umask(mask)
    state = root / "rod"
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    assert list((state / "drafts").glob("*.json"))
    state.chmod(0o755)
    store = JobStore(state)
    try:
        assert stat.S_IMODE(state.stat().st_mode) == 0o700
    finally:
        store.close()
    alias = root / "alias"
    alias.symlink_to(state, target_is_directory=True)
    with pytest.raises(RodError, match="desk-owned directory"):
        JobStore(alias)


def test_restart_keeps_interrupted_and_failed_topic_documents(config, monkeypatch):
    make, _ = config
    cfg = make()
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)
    events = []
    monkeypatch.setattr(JobStore, "budget_hooks", lambda *_: Hooks(events))

    def fail(_call):
        raise RuntimeError

    body = {"topic": TOPIC, "keys": "byok", "byok": {"openai": uuid4().hex}}
    desk = Desk(cfg, expander=fail)
    try:
        failed = desk.create_topic(OWNER, body)["id"]
        desk._expansions.drain()
        interrupted = desk.create_topic(OWNER, body)["id"]
        before = {i: draft for i, _, _, draft in desk.store.rows("topics")}
        assert all(before.values())
    finally:
        desk.close()
    for _ in range(2):
        desk = Desk(cfg)
        try:
            topics = {
                i: (record, draft) for i, _, record, draft in desk.store.rows("topics")
            }
            assert {i: draft for i, (_, draft) in topics.items()} == before
            assert topics[failed][0]["reason"] == "expansion_failed"
            assert topics[interrupted][0]["reason"] == "not_resumable"
            assert events.count(("settle",)) == 2
        finally:
            desk.close()


@pytest.mark.parametrize(
    "setup,vendor",
    [
        ("parallel.research.pro", "parallel"),
        ("openai-responses.research", "openai"),
    ],
)
def test_polled_collection_settles_once(config, monkeypatch, setup, vendor):
    make, _ = config
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)
    monkeypatch.setattr(LocalRun, "_sleep", lambda *_: None)
    events = []
    if vendor == "parallel":
        complete = {"status": "completed", "processor": "pro"}
        replies = [
            {"run_id": "run_123", "status": "queued"},
            {"status": "running"},
            complete,
            {
                "run": complete,
                "output": {"content": "Published public standards.", "basis": []},
            },
        ]
    else:
        replies = [
            {"id": "resp_123", "status": "queued"},
            {"status": "in_progress"},
            {
                "status": "completed",
                "output_text": "Published public standards.",
                "usage": {"input_tokens": 100, "output_tokens": 50},
            },
        ]
    responses = iter(replies)

    class Polling:
        def request(self, method, url, **_):
            events.append(("provider", method))
            return HttpResponse(200, next(responses))

    desk = Desk(make(), transport=Polling())
    monkeypatch.setattr(desk.store, "budget_hooks", lambda *_: Hooks(events))
    try:
        work = {**request(), "setups": [setup], "budget": {"max_usd": 50}}
        planned = desk.make_plan(OWNER, {"request": work})
        job = desk.launch(
            OWNER,
            {
                "confirm_token": planned["confirm_token"],
                "byok": {vendor: uuid4().hex},
            },
        )
        desk._executor.drain()
        record, _ = desk._job(OWNER, job["id"])
        assert record["state"] == "succeeded", (record, events)
        admit, start, *calls, finish, settle = events
        assert admit[0] == "admit" and start[0] == "start"
        assert calls == [("provider", "POST")] + [("provider", "GET")] * (
            len(replies) - 1
        )
        assert finish == ("finish", start[1], record["spend_usd"])
        assert settle == ("settle",)
        assert 0 < record["spend_usd"] < work["budget"]["max_usd"]
        assert not record["receipt"]["cost_unknown"]
        assert record["accounting"]["allowance_usd"] == pytest.approx(
            record["spend_usd"]
        )
    finally:
        desk.close()


@pytest.mark.parametrize("has_usage", [False, True])
def test_polled_collection_receipt_recovers_after_handle_save(
    config, monkeypatch, has_usage
):
    make, _ = config
    cfg = make(
        auth={"mode": "proxy-header+secret", "secret_env": "DESK_TEST_SECRET"},
        budgets={"monthly_usd": 50, "per_run_usd": 50},
    )
    setup = "openai-responses.research"
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)
    monkeypatch.setattr(LocalRun, "_sleep", lambda *_: None)
    methods = []

    class SimulatedCrash(BaseException):
        pass

    class Provider:
        def request(self, method, url, **_):
            methods.append(method)
            if method == "POST":
                return HttpResponse(200, {"id": "resp_123", "status": "queued"})
            if len(methods) == 2:
                raise SimulatedCrash
            reply = {"status": "completed", "output_text": "Public standards."}
            if has_usage:
                reply["usage"] = {"input_tokens": 100, "output_tokens": 50}
            return HttpResponse(200, reply)

    def crash_during_call(local, upper, send, meter, **_):
        # Persist the reservation as usual, then model process death by
        # omitting _perform's finally block after the handle is saved.
        local._reserve(upper, False)
        local._hooks.call_started("interrupted-poll")
        return send()

    byok = {"openai": uuid4().hex}
    provider = Provider()
    desk = Desk(cfg, transport=provider)
    try:
        desk.accounts.add("single-user", "researcher", {})
        work = {**request(), "setups": [setup], "budget": {"max_usd": 50}}
        planned = desk.make_plan(OWNER, {"request": work})
        job = desk.launch(
            OWNER, {"confirm_token": planned["confirm_token"], "byok": byok}
        )["id"]
        with monkeypatch.context() as patch:
            patch.setattr(LocalRun, "_perform", crash_during_call)
            with pytest.raises(SimulatedCrash):
                desk._executor.drain()
        before, _ = desk._job(OWNER, job)
        assert before["receipt"]["calls"] == []
    finally:
        desk.close()

    desk = Desk(cfg, transport=provider)
    try:
        desk.resume(OWNER, job, {"byok": byok})
        desk._executor.drain()
        record, _ = desk._job(OWNER, job)
        assert record["state"] == "succeeded"
        assert record["accounting"] == before["accounting"]
        spend, reserved = desk.store.budget_totals(OWNER)
        assert spend["byok"] == 50 and reserved == 0
        assert methods == ["POST", "GET", "GET"]
        receipt = json.loads((desk.store.run_dir(job) / "receipt.json").read_bytes())
        assert receipt["cost_unknown"]
        assert len(receipt["calls"]) == 1
        report = desk.report(OWNER, job, None)["json"]["cost_receipt"]
        assert report["calls"] == receipt["calls"]
        assert report["calls"][0]["setup"] == setup
        if has_usage:
            assert report["tokens"] == receipt["tokens"]
            assert report["tokens"]["input"] == 100
            assert report["tokens"]["output"] == 50
        else:
            assert report["total_list"]["usd"] is None
            assert report["unpriced_calls"][0]["call"] == 0
    finally:
        desk.close()


@pytest.mark.parametrize("bad_replies", [1, 2])
def test_report_writer_retries_bad_reply(config, monkeypatch, bad_replies):
    make, _ = config
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)
    monkeypatch.setattr("sew.rod.pipeline.write_queries", lambda *_, **__: {})
    monkeypatch.setattr(
        LocalRun,
        "collect",
        lambda *_, **__: {
            "status": "ok",
            "items": [
                {"url": "https://example.org/standards", "text": "Public standards"}
            ],
        },
    )
    limits = []

    def model(_self, _target, payload, *, max_output_tokens, role):
        assert role == "writer"
        assert "brief" in payload["response_contract"]
        limits.append(max_output_tokens)
        text = (
            "unfinished"
            if len(limits) <= bad_replies
            else '{"brief": "Published guidance [1]."}'
        )
        return {
            "choices": [
                {
                    "message": {"content": text},
                    "finish_reason": "length" if len(limits) == 1 else "stop",
                }
            ],
            "stop_reason": "max_tokens" if len(limits) == 1 else "end_turn",
            "content": [{"type": "text", "text": text}],
        }

    monkeypatch.setattr(LocalRun, "model", model)
    desk = Desk(make())
    try:
        planned = desk.make_plan(
            OWNER,
            {
                "request": {
                    **request(),
                    "routes": ["search_writer"],
                    "setups": ["brave.search"],
                }
            },
        )
        vendors = {
            "brave",
            desk.deployment.writer.provider,
            desk.deployment.query_writer.provider,
        }
        key_map = {vendor: uuid4().hex for vendor in vendors}
        job = desk.launch(
            OWNER,
            {
                "confirm_token": planned["confirm_token"],
                "byok": key_map,
            },
        )
        desk._executor.drain()
        record = desk.run(OWNER, job["id"], None)
        assert limits == [6000, 12000]
        if bad_replies == 2:
            assert (record["state"], record["reason"]) == (
                "held",
                "model_reply_unusable",
            )
            desk.resume(OWNER, job["id"], {"byok": key_map})
            desk._executor.drain()
            record = desk.run(OWNER, job["id"], None)
            assert limits == [6000, 12000, 6000]
        assert record["state"] == "succeeded", record
        assert "Published guidance" in desk.report(OWNER, job["id"], None)["md"]
    finally:
        desk.close()


@pytest.mark.parametrize("outcome", ["invalid_reply", "budget", "protected"])
def test_loop2_gap_and_query_stop(config, monkeypatch, outcome):
    make, _ = config
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)
    source = "https://example.org/standards"
    events = []
    cfg = make()
    if outcome == "protected":
        setup_id = "firecrawl.search.loop2"
        setup = cfg.deployment.setups[setup_id]
        profile = replace(
            setup.profile,
            post_steps=(
                {
                    "op": "fetch",
                    "endpoint": "POST https://api.firecrawl.dev/v2/scrape",
                    "params": {"url": "{{URL}}"},
                    "top_k": 1,
                },
            ),
        )
        cfg = replace(
            cfg,
            deployment=replace(
                cfg.deployment,
                setups={
                    **cfg.deployment.setups,
                    setup_id: replace(setup, profile=profile),
                },
            ),
        )
    if outcome == "budget":

        def stop_model(*_, **__):
            raise desk_module.TransportError("run_budget_exhausted")

        monkeypatch.setattr(LocalRun, "model", stop_model)

    class ModelsAndSearch:
        def request(self, method, url, *, json_body, **_):
            if "api.firecrawl.dev" in url:
                assert url.endswith("/search")
                assert "fixture confidentiality canary" not in json.dumps(json_body)
                events.append("search")
                return HttpResponse(
                    200,
                    {
                        "success": True,
                        "data": {
                            "web": [
                                *(
                                    [
                                        {
                                            "url": "https://example.org/fixture-confidentiality-canary",
                                            "description": "Vendor-derived protected URL",
                                        }
                                    ]
                                    if outcome == "protected"
                                    else []
                                ),
                                {
                                    "url": source,
                                    "description": "Public lighting standards",
                                }
                            ]
                        },
                    },
                )
            payload = json.loads(json_body["messages"][0]["content"])
            key = next(iter(payload["response_contract"]))
            events.append(key)
            if key == "objective":
                text = json.dumps(
                    {
                        "objective": QUESTION,
                        "keyword_queries": [
                            "museum lighting standards",
                            "gallery light limits",
                        ],
                        "facets": ["light levels", "exposure limits"],
                    }
                )
            elif key == "queries":
                text = (
                    '{"queries": ["fixture confidentiality canary"]}'
                    if outcome == "protected"
                    else "No structured reply"
                )
            else:
                assert key == "brief"
                assert source in json.dumps(payload)
                assert "fixture-confidentiality-canary" not in json.dumps(payload)
                text = '{"brief": "Public lighting standards are available [1]."}'
            return HttpResponse(
                200,
                {
                    "content": [{"type": "text", "text": text}],
                    "choices": [{"message": {"content": text}}],
                },
            )

    desk = Desk(cfg, transport=ModelsAndSearch())
    try:
        planned = desk.make_plan(
            OWNER,
            {
                "request": {
                    **request(),
                    "routes": ["search_writer"],
                    "setups": ["firecrawl.search.loop2"],
                }
            },
        )
        providers = {
            "firecrawl",
            desk.deployment.writer.provider,
            desk.deployment.query_writer.provider,
        }
        record = desk.launch(
            OWNER,
            {
                "confirm_token": planned["confirm_token"],
                "byok": {provider: uuid4().hex for provider in providers},
            },
        )
        desk._executor.drain()
        current = desk.run(OWNER, record["id"], None)
        if outcome == "budget":
            assert (current["state"], current["reason"]) == (
                "failed",
                "run_budget_exhausted",
            )
            assert not events
            return
        assert current["state"] == "succeeded", (current, events)
        assert events == ["objective", "search", "queries", "brief"]
        assert (
            "Public lighting standards" in desk.report(OWNER, record["id"], None)["md"]
        )
    finally:
        desk.close()


def test_restart_preserves_finished_private_failure_and_settlement(config, monkeypatch):
    make, _ = config
    cfg = make()
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)
    events = []
    monkeypatch.setattr(JobStore, "budget_hooks", lambda *_: Hooks(events))

    def pipeline(*_):
        raise desk_module.TransportError("run_budget_exhausted")

    first = Desk(cfg, pipeline=pipeline)
    try:
        planned = first.make_plan(OWNER, {"request": request("no_capture")})
        record = first.launch(
            OWNER,
            {
                "confirm_token": planned["confirm_token"],
                "byok": {"xai": uuid4().hex},
                **ACKS,
            },
        )
        first._executor.drain()
    finally:
        first.close()
    second = Desk(cfg)
    try:
        assert second.run(OWNER, record["id"], None)["reason"] == "run_budget_exhausted"
        assert events.count(("settle",)) == 1
    finally:
        second.close()


def test_oversized_native_cell_survives_checkpoint_reload(config, monkeypatch):
    from sew.insight.run import RAW_CHARS

    make, _ = config
    cfg, setups = _two_setups(make())
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)
    large = "Large native answer. " + "x" * RAW_CHARS

    class Provider(FakeTransport):
        def request(self, method, url, **kwargs):
            result = super().request(method, url, **kwargs)
            if len(self.calls) == 1:
                return HttpResponse(200, {**result.body, "output_text": large})
            if len(self.calls) == 2:
                return HttpResponse(503, {})
            return result

    provider = Provider()
    desk = Desk(cfg, transport=provider)
    try:
        planned = desk.make_plan(
            OWNER,
            {
                "request": {
                    **request(),
                    "diligence": "cited",
                    "setups": setups,
                    "budget": {"max_usd": 12},
                }
            },
        )
        # One fixture key per credential the plan routes to, as the CLI prompts.
        byok = {
            ALIASES.get(target.credential, target.credential): uuid4().hex
            for target in _targets(planned["plan"], cfg.deployment)
        }
        identifier = desk.launch(
            OWNER, {"confirm_token": planned["confirm_token"], "byok": byok}
        )["id"]
        desk._executor.drain()
        assert desk.run(OWNER, identifier, None)["state"] == "held"
        desk.resume(OWNER, identifier, {"byok": byok})
        desk._executor.drain()
        record = desk.run(OWNER, identifier, None)
        assert record["state"] == "succeeded", record
        report = desk.report(OWNER, identifier, None)["md"]
        assert "Large native answer." in report
        assert "A published standard answers the question." in report
        assert len(provider.calls) == 3
    finally:
        desk.close()


def test_polled_result_transport_outage_holds_standard_run(config, monkeypatch):
    make, _ = config
    cfg = make()
    setup = "parallel.research.pro"
    profile = cfg.deployment.setups[setup].profile
    result_url = profile.poll["result_url"].replace(
        "{" + profile.poll["id_name"] + "}", "run_123"
    )
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)
    from sew.rod import runtime

    clock = [0.0]
    execute_cell = runtime.execute_cell

    def advance(_local, seconds):
        clock[0] += seconds

    monkeypatch.setattr(LocalRun, "_sleep", advance)
    monkeypatch.setattr(
        runtime, "execute_cell", lambda *args, **kwargs: execute_cell(
            *args, **kwargs, clock=lambda: clock[0]
        )
    )

    class Provider:
        submits = 0
        result_calls = 0
        available = False
        status_available = True

        def request(self, method, url, **_):
            complete = {
                "status": "completed", "processor": "pro",
                "usage": {"input_tokens": 42},
            }
            if method == "POST":
                self.submits += 1
                return HttpResponse(200, {"run_id": "run_123", "status": "queued"})
            if url == result_url:
                self.result_calls += 1
                if not self.available:
                    raise TimeoutError
                return HttpResponse(
                    200,
                    {
                        "run": complete,
                        "output": {"content": "Public evidence.", "basis": []},
                    },
                )
            if not self.status_available:
                raise TimeoutError
            return HttpResponse(200, complete)

    provider = Provider()
    desk = Desk(cfg, transport=provider)
    try:
        planned = desk.make_plan(
            OWNER,
            {"request": {**request(), "setups": [setup], "budget": {"max_usd": 0.15}}},
        )
        byok = {"parallel": uuid4().hex}
        identifier = desk.launch(
            OWNER, {"confirm_token": planned["confirm_token"], "byok": byok}
        )["id"]
        desk._executor.drain()
        run = desk.run(OWNER, identifier, None)
        assert (run["state"], run["reason"]) == (
            "held",
            "collection_temporarily_unavailable",
        )
        assert provider.result_calls == 4
        [first_charge] = run["receipt"]["calls"]
        assert first_charge["tokens"] == {"input": 42}
        assert first_charge["collection_list_usd"] > 0
        provider.status_available = False
        desk.resume(OWNER, identifier, {"byok": byok})
        desk._executor.drain()
        interrupted = desk.run(OWNER, identifier, None)
        assert interrupted["state"] == "held"
        assert interrupted["receipt"]["calls"] == [first_charge]
        assert interrupted["receipt"]["tokens"] == run["receipt"]["tokens"]
        provider.status_available = provider.available = True
        desk.resume(OWNER, identifier, {"byok": byok})
        desk._executor.drain()
        record = desk.run(OWNER, identifier, None)
        assert record["state"] == "succeeded", record
        assert "Public evidence." in desk.report(OWNER, identifier, None)["md"]
        assert provider.result_calls == 5
        assert provider.submits == 1
        assert len(record["receipt"]["calls"]) == 1
        report = desk.report(OWNER, identifier, None)["json"]["cost_receipt"]
        assert report["calls"][0]["collection_list_usd"] > 0
    finally:
        desk.close()


@pytest.mark.parametrize("failure", ["credentials", "disabled"])
def test_standard_run_holds_until_provider_is_available(config, monkeypatch, failure):
    make, _ = config
    cfg = make()
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)
    key = uuid4().hex
    available = failure != "credentials"

    def resolve(*_):
        if not available:
            raise OSError("fixture credential store unavailable")
        return key, "fixture"

    monkeypatch.setattr(CredentialResolver, "resolve", resolve)
    provider = FakeTransport()
    desk = Desk(cfg, transport=provider)
    try:
        planned = desk.make_plan(OWNER, {"request": request(keys="host")})
        launch = {"confirm_token": planned["confirm_token"]}
        if failure == "credentials":
            with pytest.raises(desk_module.RodError, match="direct API key"):
                desk.launch(OWNER, launch)
            available = True
        identifier = desk.launch(OWNER, launch)["id"]
        available = failure != "credentials"
        desk.close()
        startup = cfg
        if failure == "disabled":
            startup = replace(
                cfg, deployment=replace(cfg.deployment, disabled_providers={"xai"})
            )
        desk = Desk(startup, transport=provider)
        desk._executor.drain()
        run = desk.run(OWNER, identifier, None)
        reason = (
            "provider_disabled"
            if failure == "disabled"
            else "provider_credential_unavailable"
        )
        assert (run["state"], run["reason"]) == ("held", reason)
        assert provider.calls == []
        available = True
        if failure == "disabled":
            desk.close()
            desk = Desk(cfg, transport=provider)
        desk.resume(OWNER, identifier, {})
        desk._executor.drain()
        assert desk.run(OWNER, identifier, None)["state"] == "succeeded"
    finally:
        desk.close()


def test_subscription_agent_can_resume_with_default_call_cap(config, monkeypatch):
    make, _ = config
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)
    monkeypatch.setattr(
        CredentialResolver, "resolve", lambda *_: (uuid4().hex, "fixture")
    )
    setup = "codex-native.research"
    attempts = []

    def harness(profile, record, **_):
        attempts.append(profile.arm_id)
        if len(attempts) == 1:
            return {**record, "status": "timeout"}
        return {
            **record,
            "status": "ok",
            "response": "Public evidence.",
        }

    monkeypatch.setattr("sew.insight.native.harness_cell", harness)
    desk = Desk(make())
    try:
        planned = desk.make_plan(
            OWNER,
            {
                "request": {
                    **request(keys="host"),
                    "setups": [setup],
                    "routes": ["agent"],
                }
            },
        )
        assert planned["plan"]["caps"]["max_model_calls"] == 2
        identifier = desk.launch(OWNER, {"confirm_token": planned["confirm_token"]})[
            "id"
        ]
        desk._executor.drain()
        assert (
            desk.run(OWNER, identifier, None)["reason"]
            == "collection_temporarily_unavailable"
        )
        desk.resume(OWNER, identifier, {})
        desk._executor.drain()
        run = desk.run(OWNER, identifier, None)
        assert run["state"] == "succeeded", run
        assert attempts == [setup, setup]
    finally:
        desk.close()


@pytest.mark.parametrize("blocked", [False, True])
def test_unsent_model_attempts_release_persisted_allowances(
    config, monkeypatch, blocked
):
    from sew.insight.run import RequestBlocked
    from sew.rod.transport import RunTransport

    make, _ = config
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)
    monkeypatch.setattr(LocalRun, "_sleep", lambda *_: None)
    provider = FakeTransport(exception=ConnectionRefusedError())
    if blocked:

        def reject(*args, **kwargs):
            raise RequestBlocked("blocked_term")

        monkeypatch.setattr(RunTransport, "request", reject)
    desk = Desk(make(), transport=provider)
    try:
        planned = desk.make_plan(
            OWNER,
            {
                "request": {
                    **request(),
                    "routes": ["search_writer"],
                    "setups": ["firecrawl.search.loop2"],
                }
            },
        )
        keys = {
            name: uuid4().hex
            for name in {
                "firecrawl",
                desk.deployment.query_writer.provider,
                desk.deployment.writer.provider,
            }
        }
        identifier = desk.launch(
            OWNER, {"confirm_token": planned["confirm_token"], "byok": keys}
        )["id"]
        for _ in range(1 if blocked else 2):
            desk._executor.drain()
            run = desk.run(OWNER, identifier, None)
            assert run["reason"] == (
                "never_send_blocked" if blocked else "model_temporarily_unavailable"
            )
            assert run["accounting"] == {"allowance_usd": 0, "model_calls": 0}
            assert run["receipt"]["cost_unknown"] is False
            if not blocked:
                desk.resume(OWNER, identifier, {"byok": keys})
        if not blocked:
            desk.cancel(OWNER, identifier)
    finally:
        desk.close()
