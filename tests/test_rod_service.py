import json
import socket
import stat
from contextlib import ExitStack, closing, contextmanager
from dataclasses import replace
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from uuid import uuid4

import pytest
import yaml

from sew.providers import HttpResponse
from sew.kernel import PlannedUnit
from sew.kernel.contract import CONTRACT
from sew.cli import main
from sew.rod import desk as desk_module
from sew.rod.budget import BudgetContext
from sew.rod.config import load_config
from sew.rod.desk import Desk
from sew.rod.drafts import ExpansionReply
from sew.rod.jobs import owner_id
from sew.rod.request import RodError
from sew.rod.service import UnixConnection, listener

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

    def shutdown(self, *, wait):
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
        make(auth={"mode": "proxy-header"})
    for secret in (None, "", "é" * 15 + "x"):
        env.clear()
        if secret is not None:
            env["DESK_TEST_SECRET"] = secret
        with pytest.raises(RodError, match="32 UTF-8 bytes"):
            make(auth={"mode": "proxy-header+secret", "secret_env": "DESK_TEST_SECRET"})
    env["DESK_TEST_SECRET"] = "é" * 16
    make(auth={"mode": "proxy-header+secret", "secret_env": "DESK_TEST_SECRET"})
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
        cfg = make(listen={"socket": str(path)}, auth={"mode": "proxy-header"})
        with ExitStack() as stack:
            server = listener(cfg, stack)
            assert server.address_family == socket.AF_UNIX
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
        cfg = make(auth={"mode": mode, "secret_env": "DESK_TEST_SECRET"}, **options)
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
        writes.append(("PATCH", f"/v1/runs/{item}/sharing"))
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
        assert desk.run(OWNER, record["id"], None)["state"] == (
            "failed" if error else "succeeded"
        )
        entries = events[1:-1]
        assert len(entries) == 3 * len(transport.calls)
        assert events[-1] == ("settle",)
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
        desk._executor.drain()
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


def test_api_plan_confirmation_and_private_reports(config, tmp_path):
    make, env = config
    cfg = make(auth={"mode": "proxy-header+secret", "secret_env": "DESK_TEST_SECRET"})
    transport = FakeTransport()
    secret = uuid4().hex
    headers = {
        "Origin": ORIGIN,
        "Content-Type": "application/json",
        "Tailscale-User-Login": "owner",
        "X-Rod-Proxy-Secret": env["DESK_TEST_SECRET"],
    }
    with api(cfg, transport=transport) as (call, desk):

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
        assert client(
            "POST", "/v1/options/evaluate", {"request": request("no_capture")}
        )[2]["available"]
        draft = {**request(), "setups": [], "input": {"questions": [""]}}
        evaluated = client("POST", "/v1/options/evaluate", {"request": draft})[2]
        assert not evaluated["input"]["available"] and evaluated["setups"]
        assert snapshot == {
            path: path.read_bytes()
            for path in desk.store.root.rglob("*")
            if path.is_file()
        }
        status, _, planned = client(
            "POST", "/v1/plans", {"request": request("no_capture")}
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
        assert len(client("GET", "/v1/runs")[2]["runs"]) == 1
        assert client("GET", path + "/evidence")[0] == 404
        assert client("PATCH", path + "/sharing", {"sharing": "team"})[0] == 400
        bundle = client("GET", path + "/report?format=bundle")[2]
        for kind in ("md", "json", "html"):
            assert client("GET", path + f"/report?format={kind}")[2] == bundle[kind]
        assert "cannot be reproduced" in bundle["md"]
        assert client("POST", path + "/discard", {})[0] == 200
        assert client("GET", path + "/report")[0] == 404
    for artifact in (tmp_path / "state").rglob("*"):
        if artifact.is_file():
            for canary in (QUESTION, secret, "fixture confidentiality canary"):
                assert canary.encode() not in artifact.read_bytes()


def test_frozen_topic_revision_and_private_visibility(config):
    make, env = config
    cfg = make(auth={"mode": "proxy-header+secret", "secret_env": "DESK_TEST_SECRET"})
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
        assert call("POST", path + "/questions", {}, headers)[2]["state"] == "frozen"
        status, _, plan = call("POST", "/v1/plans", {"request": work}, headers)
        assert (
            status == 201
            and plan["plan"]["frozen_set"]["questions"][0]["text"] == QUESTION
        )
        assert (
            call(
                "POST",
                path + "/questions",
                {"questions": ["What changed in the revised standard?"]},
                headers,
            )[0]
            == 200
        )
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
        assert events[-2:] == [("unit_cancel", "fixture"), ("settle",)]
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
        assert second.run(OWNER, byok, None)["reason"] == "keys_required"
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


@pytest.mark.parametrize("retention", ["standard", "no_capture"])
def test_publication_pipeline_uses_existing_grading_and_evidence(
    config, monkeypatch, retention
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
    fact = "A new buffer holds 32 entries."
    monkeypatch.setattr(
        "sew.rod.runtime.capture_page",
        lambda url, **_: {"status": "captured", "text": fact, "resolved_url": url},
    )

    class Models:
        def request(self, method, url, *, json_body, **_):
            if "api.x.ai" in url:
                return HttpResponse(
                    200, {**fixture, "usage": {"cost_in_usd_ticks": 1000}}
                )
            payload = json.loads(json_body["messages"][0]["content"])
            contract = payload["response_contract"]
            if key := next(iter(contract)):
                if key == "claims":
                    reply = {
                        "claims": []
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
            return HttpResponse(
                200,
                {
                    "content": [{"type": "text", "text": text}],
                    "choices": [{"message": {"content": text}}],
                    "usage": {
                        "input_tokens": 12,
                        "output_tokens": 9,
                        "prompt_tokens": 12,
                        "completion_tokens": 9,
                    },
                },
            )

    desk = Desk(cfg, transport=Models())
    try:
        work = {
            **request(retention),
            "diligence": "verified",
            "setups": setups,
            "publication_grade": True,
            "budget": {"max_usd": 40},
        }
        planned = desk.make_plan(OWNER, {"request": work})
        record = desk.launch(
            OWNER,
            {
                "confirm_token": planned["confirm_token"],
                "byok": {
                    vendor: uuid4().hex for vendor in ("xai", "anthropic", "openai")
                },
                **ACKS,
            },
        )
        desk._executor.drain()
        assert desk.run(OWNER, record["id"], None)["state"] == "succeeded"
        report = desk.report(OWNER, record["id"], None)["json"]
        assert report["verification"]["supported"] == 2
        assert report["rubric"]["version"] == "report-quality-v1"
        assert set(report["rubric"]["judges"].values()) == {"anthropic", "openai"}
        assert report["rubric"]["binary_agreement"]["coverage"]["exact_agreement"] == 1
        if retention == "standard":
            evidence = desk.evidence(OWNER, record["id"], None)
            assert evidence["pages"][0]["url"] == page_url
        else:
            assert {p.name for p in desk.store.run_dir(record["id"]).iterdir()} == {
                "receipt.json"
            }
    finally:
        desk.close()
