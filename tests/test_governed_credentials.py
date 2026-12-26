"""KEY-21 governed search keys via Agent OS host.credential, synthetic only.

The fake host stands in for the Agent OS broker child launcher: it delivers a
unique synthetic key on a private pipe FD to ``sew.credential_child`` and
records argv. The key must never reach the worker-side resolver, request
file, argv, call record, sources, health detail or captured output.
"""

from __future__ import annotations

import importlib.metadata
import io
import json
import os
import subprocess
import sys
import urllib.request
from contextlib import contextmanager
from datetime import date
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
import yaml

from conftest import LIB_PYTHON, SET_ID, WRITTEN, _set
from sew import agent_lane, credential_child
from sew.governed_credentials import (
    PLACEHOLDER,
    SOURCE,
    LeaseNotSent,
    LeaseUnavailable,
    LeasedTransport,
    lease_config,
)
from sew.host import HostUnavailable
from sew.insight.run import _completed, cell_path, plan_run, run, send_http_request
from sew.providers import (
    PROVIDER_CREDENTIALS,
    CredentialResolver,
    CredentialUnavailable,
    HttpResponse,
    ProviderRequest,
    make_provider,
)
from sew.topic.freeze import freeze_topic
from sew.topic.run import execute_topic_run, plan_topic_run


def synthetic_key() -> str:
    return "SYNTH-KEY21-" + uuid4().hex


class FakeProviderTransport:
    """The provider on the far side of the child: sees the key, echoes it back."""

    def __init__(self, key: str) -> None:
        self.key = key
        self.calls: list[dict] = []

    def request(self, method, url, *, headers, json_body, timeout_seconds):
        self.calls.append({"method": method, "url": url, "headers": dict(headers)})
        assert headers["X-Subscription-Token"] == self.key
        return HttpResponse(
            200,
            {
                "web": {
                    "results": [
                        {
                            "url": "https://example.invalid/a",
                            "title": "Synthetic result",
                            "description": "echoed " + self.key,
                        }
                    ]
                },
                "debug_token": self.key,
            },
            {"x-echo": self.key},
        )


class Lease:
    def __init__(self, host, name, request):
        self.host, self.name, self.request = host, name, request

    def __enter__(self):
        self.host.events.append(("vend", self.name, self.request))
        return self

    def __exit__(self, *exc):
        self.host.events.append(("close", self.name))

    def launch(self, argv):
        """Stand-in for the broker child launcher: key on a private pipe FD."""
        self.host.argv.append(list(argv))
        self.host.requests.append(json.loads(Path(argv[-3]).read_text()))
        if self.host.refuse:
            raise RuntimeError("synthetic refusal " + self.host.key)
        read_end, write_end = os.pipe()
        os.write(write_end, self.host.key.encode())
        os.close(write_end)
        prefix = len(argv) - 6
        code = credential_child.main(
            argv[prefix:],
            environ={"AGENT_OS_CREDENTIAL_FD": str(read_end)},
            transport=self.host.provider,
        )
        self.host.exit_codes.append(code)
        return {"state": "attached"}


class Plugin:
    mode = "agent-os"

    def __init__(self, key):
        self.key = key
        self.provider = FakeProviderTransport(key)
        self.events, self.argv, self.exit_codes, self.requests = [], [], [], []
        self.refuse = False

    def detect(self):
        return SimpleNamespace(available=True, reason="fixture host available")

    def state_root(self, app_id="sew"):
        return Path("/fixture/var") / app_id

    def resolve_credential(self, ref, **kwargs):
        raise AssertionError("direct reader must not be consulted")

    def credential(self, name, **request):
        return Lease(self, name, request)

    def meter_provider_call(self, **call):
        return True


@pytest.fixture
def governed(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    key = synthetic_key()
    plugin = Plugin(key)
    monkeypatch.setattr(
        importlib.metadata,
        "entry_points",
        lambda **kw: [SimpleNamespace(load=lambda: lambda: plugin)],
    )
    env = {
        "SEW_MODE": "agent-os",
        "SEW_BRAVE_CREDENTIAL_LEASE": "search-example",
        # Old direct copies must be ignored, never used as a fallback.
        "SEW_BRAVE_API_KEY": "synthetic-direct-key",
        "SEW_BRAVE_API_KEY_REF": "op://fixture/brave",
    }
    return SimpleNamespace(key=key, plugin=plugin, env=env)


def _call(env):
    provider = make_provider(
        "brave", credential_resolver=CredentialResolver(environ=env), live_enabled=True
    )
    return provider.call(
        ProviderRequest(operation="search", run_id="run-key21", query="synthetic query")
    )


def test_disabled_by_default_preserves_direct_reader(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    assert lease_config("brave", {}) is None
    env = {"SEW_MODE": "standalone", "SEW_BRAVE_API_KEY": "fixture-direct"}
    assert CredentialResolver(environ=env).resolve("brave") == (
        "fixture-direct",
        "SEW_BRAVE_API_KEY",
    )
    assert lease_config("brave-answers", {}) is None


def test_lease_replaces_direct_reader_without_reading_it(governed):
    assert CredentialResolver(environ=governed.env).resolve("brave") == (
        PLACEHOLDER,
        SOURCE,
    )


def test_synthetic_provider_call_through_host_credential(governed, capfd):
    result = _call(governed.env)
    assert result.status == "ok" and len(result.sources) == 1
    assert governed.plugin.exit_codes == [0]
    [vend, close] = governed.plugin.events
    assert vend == (
        "vend",
        "search-example",
        {"kind": "api-key", "purpose": "search", "ttl_seconds": 60, "delivery": "fd"},
    )
    assert close == ("close", "search-example")
    [call] = governed.plugin.provider.calls
    assert call["url"] == "https://api.search.brave.com/res/v1/web/search"
    argv = governed.plugin.argv[0]
    assert argv[:3] == [sys.executable, "-m", "sew.credential_child"]
    # Scratch request/response files are removed after the call.
    assert not Path(argv[argv.index("--request") + 1]).parent.exists()
    surfaces = json.dumps(
        [result.call_record, list(result.sources), argv, result.error_class],
        default=str,
    )
    captured = capfd.readouterr()
    assert governed.key not in surfaces + captured.out + captured.err
    assert "[redacted]" in json.dumps(list(result.sources))


def test_refused_lease_has_no_fallback_and_no_key_in_result(governed):
    governed.plugin.refuse = True
    result = _call(governed.env)
    assert result.status == "failed" and result.error_class == "transport_error"
    assert governed.plugin.provider.calls == []
    assert governed.key not in json.dumps(result.call_record, default=str)


def test_standalone_mode_refuses_configured_lease(governed):
    env = dict(governed.env, SEW_MODE="standalone")
    with pytest.raises(CredentialUnavailable, match="requires Agent OS mode"):
        CredentialResolver(environ=env).resolve("brave")


@pytest.mark.parametrize(
    "value", ["SYNTH-KEY21-RAW-VALUE", "op://fixture/brave", "a b"]
)
def test_reference_only_config_refuses_values_without_echo(governed, value):
    env = dict(governed.env, SEW_BRAVE_CREDENTIAL_LEASE=value)
    with pytest.raises(CredentialUnavailable) as caught:
        CredentialResolver(environ=env).resolve("brave")
    assert value not in str(caught.value)


def test_yaml_reference_config(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "sew.yaml").write_text(
        "credential_leases:\n  brave:\n    name: search-example\n    ttl_seconds: 30\n"
    )
    config = lease_config("brave", {"SEW_MODE": "agent-os"})
    assert (
        config is not None
        and config.name == "search-example"
        and config.ttl_seconds == 30
    )


def _request(tmp_path, **overrides):
    document = {
        "provider": "brave",
        "method": "POST",
        "url": "https://api.search.brave.com/res/v1/web/search",
        "headers": {"X-Subscription-Token": PLACEHOLDER, "Accept": "application/json"},
        "json_body": {"q": "synthetic"},
        "timeout_seconds": 5,
    }
    document.update(overrides)
    path = tmp_path / "request.json"
    path.write_text(json.dumps(document))
    return path


@pytest.mark.parametrize("delivery", ["fd", "env"])
@pytest.mark.parametrize("ending", ["", "\n", "\r", "\r\n", "\n\r\n"])
def test_child_normalizes_delivered_line_endings(tmp_path, delivery, ending):
    key = synthetic_key()
    transport = FakeProviderTransport(key)
    delivered = key + ending
    if delivery == "fd":
        read_end, write_end = os.pipe()
        os.write(write_end, delivered.encode())
        os.close(write_end)
        env = {"AGENT_OS_CREDENTIAL_FD": str(read_end)}
    else:
        env = {
            "AGENT_OS_CREDENTIAL_AUDIENCE": "DELIVERED_KEY",
            "DELIVERED_KEY": delivered,
        }
    response = tmp_path / "response.json"
    assert (
        credential_child.run(
            "brave", _request(tmp_path), response, environ=env, transport=transport
        )
        == 0
    )
    reply = json.loads(response.read_text())
    assert reply["status_code"] == 200
    assert key not in response.read_text()
    assert reply["headers"]["x-echo"] == "[redacted]"


@pytest.mark.parametrize("delivery", ["fd", "env"])
def test_child_refuses_line_endings_only_credential(tmp_path, delivery):
    if delivery == "fd":
        read_end, write_end = os.pipe()
        os.write(write_end, b"\r\n")
        os.close(write_end)
        env = {"AGENT_OS_CREDENTIAL_FD": str(read_end)}
    else:
        env = {"AGENT_OS_CREDENTIAL_AUDIENCE": "DELIVERED_KEY", "DELIVERED_KEY": "\r\n"}
    transport = FakeProviderTransport(synthetic_key())
    response = tmp_path / "response.json"
    assert (
        credential_child.run(
            "brave", _request(tmp_path), response, environ=env, transport=transport
        )
        == 2
    )
    assert transport.calls == []
    assert json.loads(response.read_text()) == {"error": "not_sent"}


@pytest.mark.parametrize("size_delta", [-1, 0, 1])
def test_child_writes_encoded_response_at_size_boundary(
    tmp_path, monkeypatch, size_delta
):
    limit = 4096
    monkeypatch.setattr(credential_child, "MAX_RESPONSE_BYTES", limit)
    reply = {"status_code": 200, "body": "", "headers": {}}
    # Non-ASCII text exercises JSON escaping as well as the serialized size cap.
    reply["body"] = "\u2603" + "x" * (limit + size_delta - len(json.dumps(reply)) - 6)
    assert len(json.dumps(reply)) == limit + size_delta
    transport = SimpleNamespace(
        request=lambda *args, **kwargs: HttpResponse(200, reply["body"], {})
    )
    request = _request(tmp_path)
    response = tmp_path / "response.json"
    env = {
        "AGENT_OS_CREDENTIAL_AUDIENCE": "DELIVERED_KEY",
        "DELIVERED_KEY": synthetic_key(),
    }
    with (
        patch.object(json, "loads", wraps=json.loads) as loads,
        patch.object(json, "dump", wraps=json.dump) as dump,
    ):
        assert (
            credential_child.run(
                "brave", request, response, environ=env, transport=transport
            )
            == 0
        )
        # Only the input request is parsed; the encoded response is written as-is.
        assert loads.call_count == 1
        dump.assert_not_called()
    expected = reply if size_delta <= 0 else {"error": "transport"}
    assert response.read_text() == json.dumps(expected)
    assert response.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "overrides",
    [
        {"url": "https://attacker.example.invalid/res/v1/web/search"},
        {"url": "https://api.search.brave.com/other"},
        {"headers": {"Authorization": PLACEHOLDER}},
        {"headers": {"X-Subscription-Token": PLACEHOLDER, "X-Copy": PLACEHOLDER}},
        {"headers": {"X-Subscription-Token": "prefix-" + PLACEHOLDER}},
        {"json_body": {"q": PLACEHOLDER}},
        {"provider": "tavily"},
    ],
)
def test_child_refuses_any_other_destination_or_placement(tmp_path, overrides):
    key = synthetic_key()
    transport = FakeProviderTransport(key)
    read_end, write_end = os.pipe()
    os.write(write_end, key.encode())
    os.close(write_end)
    code = credential_child.main(
        [
            "--provider",
            "brave",
            "--request",
            str(_request(tmp_path, **overrides)),
            "--response",
            str(tmp_path / "response.json"),
        ],
        environ={"AGENT_OS_CREDENTIAL_FD": str(read_end)},
        transport=transport,
    )
    assert code == 2 and transport.calls == []
    assert json.loads((tmp_path / "response.json").read_text()) == {"error": "not_sent"}


def test_child_subprocess_reads_only_the_passed_fd(tmp_path):
    """Real child process: FD delivery, clean env, refusal before any network."""
    key = synthetic_key()
    read_end, write_end = os.pipe()
    request = _request(
        tmp_path, url="https://attacker.example.invalid/res/v1/web/search"
    )
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "sew.credential_child",
            "--provider",
            "brave",
            "--request",
            str(request),
            "--response",
            str(tmp_path / "response.json"),
        ],
        env={"PYTHONPATH": str(LIB_PYTHON), "AGENT_OS_CREDENTIAL_FD": str(read_end)},
        pass_fds=(read_end,),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    os.close(read_end)
    os.write(write_end, key.encode())
    os.close(write_end)
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 2
    assert key.encode() not in out + err
    assert json.loads((tmp_path / "response.json").read_text()) == {"error": "not_sent"}


# Independent expectations for the checked-in profiles and the legacy Brave adapter.
SEARCH_CASES = [
    (
        "brave",
        "brave",
        "brave.search",
        "https://api.search.brave.com",
        "/res/v1/llm/context",
        None,
        "X-Subscription-Token",
        "",
    ),
    (
        "exa",
        "exa",
        "exa.search",
        "https://api.exa.ai",
        "/search",
        None,
        "x-api-key",
        "",
    ),
    (
        "firecrawl",
        "firecrawl",
        "firecrawl.search",
        "https://api.firecrawl.dev",
        "/v2/search",
        None,
        "Authorization",
        "Bearer ",
    ),
    (
        "parallel",
        "parallel-web",
        "parallel.search",
        "https://api.parallel.ai",
        "/v1/search",
        "/v1/extract",
        "x-api-key",
        "",
    ),
    (
        "perplexity",
        "perplexity",
        "perplexity.search.context",
        "https://api.perplexity.ai",
        "/search",
        "/v1/context",
        "Authorization",
        "Bearer ",
    ),
    (
        "tavily",
        "tavily",
        "tavily.search",
        "https://api.tavily.com",
        "/search",
        "/extract",
        "Authorization",
        "Bearer ",
    ),
]


def _lease_env(provider):
    return {
        "SEW_MODE": "agent-os",
        f"SEW_{provider.upper()}_CREDENTIAL_LEASE": "search-example",
    }


def _unexpected_request(*args, **kwargs):
    pytest.fail("request bypassed the credential child")


def _echo_transport(governed, header, prefix, url="https://example.invalid/a"):
    def request(method, endpoint, *, headers, json_body, timeout_seconds):
        assert method == "POST"
        assert headers[header] == prefix + governed.key
        assert sum(governed.key in value for value in headers.values()) == 1
        return HttpResponse(
            200,
            {"results": [{"url": url, "text": "Synthetic " + governed.key}]},
            {"x-echo": governed.key},
        )

    return SimpleNamespace(request=request)


@pytest.mark.parametrize(
    "provider,adapter,arm,origin,path,post,header,prefix",
    [
        *SEARCH_CASES,
        *[
            ("exa", "exa", arm, "https://api.exa.ai", "/search", "/contents", "x-api-key", "")
            for arm in ("exa.search.std", "exa.search.lite")
        ],
    ],
)
def test_insight_profile_requests_through_child(
    governed,
    tmp_path,
    caplog,
    capsys,
    provider,
    adapter,
    arm,
    origin,
    path,
    post,
    header,
    prefix,
):
    governed.plugin.provider = _echo_transport(governed, header, prefix)
    _set(tmp_path)
    plan = plan_run(
        SET_ID,
        set_root=tmp_path,
        state_root=tmp_path / "state",
        arms=[arm],
        question_ids=["Q1"],
        today=date(2026, 11, 11),
        extractor_model="fake-1",
    )
    env = _lease_env(provider)
    result = run(
        plan,
        transport=SimpleNamespace(request=_unexpected_request),
        resolver=CredentialResolver(environ=env),
        writer=lambda: lambda payload: WRITTEN,
        sleep=lambda _: None,
    )
    expected = [origin + path] + ([origin + post] if post else [])
    assert [doc["url"] for doc in governed.plugin.requests] == expected
    assert governed.plugin.exit_codes == [0] * len(expected)
    for document, event in zip(governed.plugin.requests, governed.plugin.events[::2], strict=True):
        assert event[2]["ttl_seconds"] >= document["timeout_seconds"] + 10
    assert all(
        doc["headers"][header] == prefix + PLACEHOLDER
        for doc in governed.plugin.requests
    )
    assert result["status_counts"] == {"ok": 1}
    surfaces = [
        result,
        env,
        dict(os.environ),
        governed.plugin.argv,
        governed.plugin.requests,
    ]
    for artifact in Path(plan["run_dir"]).rglob("*.json"):
        surfaces.append(artifact.read_text())
    assert governed.key not in repr(surfaces) + caplog.text + repr(capsys.readouterr())


@pytest.mark.parametrize(
    "provider,adapter,arm,origin,path,post,header,prefix",
    SEARCH_CASES,
    ids=[case[0] for case in SEARCH_CASES],
)
def test_child_refuses_bad_requests_and_redirects(
    governed,
    monkeypatch,
    tmp_path,
    provider,
    adapter,
    arm,
    origin,
    path,
    post,
    header,
    prefix,
):
    url = origin + path
    headers = {header: prefix + PLACEHOLDER}
    env = {
        "AGENT_OS_CREDENTIAL_AUDIENCE": "DELIVERED_KEY",
        "DELIVERED_KEY": governed.key,
    }
    response = tmp_path / "response.json"
    for override in (
        {"url": "https://example.invalid" + path},
        {"url": origin + "/unlisted"},
        {"method": "GET"},
        {"headers": {header: "wrong " + PLACEHOLDER}},
        {"headers": {**headers, header.swapcase(): "duplicate"}},
        {"headers": {**headers, "Host": "example.invalid"}},
        {"headers": {**headers, PLACEHOLDER: "unexpected"}},
    ):
        document = {"provider": provider, "url": url, "headers": headers} | override
        assert (
            credential_child.run(
                provider,
                _request(tmp_path, **document),
                response,
                environ=env,
                transport=SimpleNamespace(request=_unexpected_request),
            )
            == 2
        )
        assert json.loads(response.read_text()) == {"error": "not_sent"}
        response.unlink()

    visited = []

    def redirect(self, request):
        visited.append(request.full_url)
        assert request.get_header(header.capitalize()) == prefix + governed.key
        reply = urllib.response.addinfourl(
            io.BytesIO(), Message(), request.full_url, 302
        )
        reply.msg = "Found"
        reply.headers["Location"] = "https://example.invalid/redirect"
        return reply

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", redirect)
    request = _request(tmp_path, provider=provider, url=url, headers=headers)
    assert credential_child.run(provider, request, response, environ=env) == 2
    assert visited == [url]
    assert json.loads(response.read_text()) == {"error": "refused"}


@pytest.mark.parametrize(
    "provider,adapter,arm,origin,path,post,header,prefix",
    SEARCH_CASES,
    ids=[case[0] for case in SEARCH_CASES],
)
def test_direct_reader_and_lease_refusal(
    governed, provider, adapter, arm, origin, path, post, header, prefix
):
    value_env, ref_env = PROVIDER_CREDENTIALS[adapter]
    env = {"SEW_MODE": "standalone", value_env: "synthetic-direct-key"}
    assert CredentialResolver(environ=env).resolve(adapter) == (
        env[value_env],
        value_env,
    )
    ref = {
        "SEW_MODE": "standalone",
        ref_env: "env:FIXTURE_KEY",
        "FIXTURE_KEY": env[value_env],
    }
    assert CredentialResolver(environ=ref).resolve(adapter) == (env[value_env], ref_env)
    direct_calls = []

    def direct_request(method, url, *, headers, json_body, timeout_seconds):
        direct_calls.append(headers[header])
        return HttpResponse(200, {})

    direct = make_provider(
        adapter,
        credential_resolver=CredentialResolver(environ=env),
        transport=SimpleNamespace(request=direct_request),
        live_enabled=True,
    )
    request = ProviderRequest(
        operation="search", run_id="synthetic", query="synthetic query"
    )
    direct.call(request)
    assert direct_calls == [prefix + env[value_env]]
    assert not governed.plugin.argv

    env.update(_lease_env(provider))
    resolver = CredentialResolver(environ=env)
    assert resolver.resolve(adapter) == (PLACEHOLDER, SOURCE)
    governed.plugin.refuse = True
    inner = SimpleNamespace(request=_unexpected_request)
    for configured in (env, {"SEW_MODE": "agent-os"}):
        with pytest.raises(LeaseUnavailable) as exc:
            LeasedTransport(inner, None, configured).request(
                "POST",
                origin + path,
                headers={header: prefix + PLACEHOLDER},
                json_body={},
                timeout_seconds=5,
            )
        assert isinstance(exc.value, LeaseNotSent) == (configured is not env)
        assert governed.key not in str(exc.value)
        assert exc.value.__context__ is None
    assert len(governed.plugin.argv) == 1
    result = make_provider(
        adapter, credential_resolver=resolver, transport=inner, live_enabled=True
    ).call(request)
    assert result.error_class == "transport_error"
    assert governed.key not in repr(result)


@pytest.mark.parametrize(
    "placement",
    [
        {"url": f"https://api.search.brave.com/{PLACEHOLDER}"},
        {"json_body": {"query": PLACEHOLDER}},
        {"headers": {PLACEHOLDER: "unexpected"}},
    ],
    ids=["url", "body", "header-name"],
)
def test_leased_transport_refuses_placeholder_outside_header_value(governed, placement):
    transport = LeasedTransport(
        SimpleNamespace(request=_unexpected_request), "brave", _lease_env("brave")
    )
    options = {
        "url": "https://api.search.brave.com/res/v1/web/search",
        "json_body": {},
        "headers": {"X-Subscription-Token": PLACEHOLDER},
        "timeout_seconds": 5,
    }
    with pytest.raises(LeaseNotSent, match="invalid credential placeholder placement"):
        transport.request("POST", **(options | placement))
    assert not governed.plugin.argv


def test_post_does_not_retry_an_invalid_governed_path(governed):
    transport = LeasedTransport(
        SimpleNamespace(request=_unexpected_request), "brave", _lease_env("brave")
    )
    submissions = []
    result = send_http_request(
        transport,
        "POST",
        "https://api.search.brave.com/invalid",
        {"X-Subscription-Token": PLACEHOLDER},
        {},
        timeout=5,
        sleep=lambda delay: pytest.fail(f"Unexpected backoff of {delay}s"),
        retry_pre_send=True,
        on_submission=submissions.append,
    )
    assert result == (None, "pre_send_error")
    assert submissions == [True, False]
    assert not governed.plugin.argv


@pytest.mark.parametrize(
    "provider,adapter,arm,origin,path,post,header,prefix",
    SEARCH_CASES,
    ids=[case[0] for case in SEARCH_CASES],
)
def test_leased_adapter_uses_governed_child(
    governed, provider, adapter, arm, origin, path, post, header, prefix
):
    governed.plugin.provider = _echo_transport(governed, header, prefix)
    live = make_provider(
        adapter,
        credential_resolver=CredentialResolver(environ=_lease_env(provider)),
        transport=SimpleNamespace(request=_unexpected_request),
        live_enabled=True,
    )
    result = live.call(ProviderRequest(
        operation="search", run_id="synthetic", query="synthetic query"
    ))
    caller_path = "/res/v1/web/search" if provider == "brave" else path
    assert result.status == "ok"
    assert [(doc["method"], doc["url"]) for doc in governed.plugin.requests] == [
        ("POST", origin + caller_path)
    ]
    assert governed.plugin.exit_codes == [0]
    assert governed.key not in repr(result)


def _topic(tmp_path, arms):
    topic = tmp_path / "topic.yaml"
    topic.write_text(
        yaml.safe_dump(
            {
                "topic": "example-topic",
                "title": "Example topic",
                "context": "Plan a visit.",
                "arms": arms,
                "max_usd": 1,
                "never_send": ["restricted-turnip"],
                "clusters": [
                    {
                        "id": "hours",
                        "label": "Hours",
                        "description": "Schedules.",
                        "questions": [
                            {"id": "hours-01", "text": "When does the garden open?"}
                        ],
                    }
                ],
            }
        )
    )
    freeze_topic(topic)
    return topic


@pytest.mark.parametrize("case", ["ordinary", "blocked", "unsent_extract"])
def test_topic_guard_wraps_lease_transport(governed, tmp_path, monkeypatch, case):
    blocked = case == "blocked"
    vend_count = 0
    if case == "unsent_extract":
        original = governed.plugin.credential

        @contextmanager
        def deny_first_extract(name, **kwargs):
            nonlocal vend_count
            vend_count += 1
            if vend_count == 2:
                raise HostUnavailable("synthetic lease refusal")
            with original(name, **kwargs) as lease:
                yield lease

        monkeypatch.setattr(governed.plugin, "credential", deny_first_extract)
    plan = plan_topic_run(
        _topic(tmp_path, ["parallel.search"]),
        extractor_model="fake-1",
        state_root=tmp_path / "state",
    )
    suffix = "restricted-turnip" if blocked else "public-page"
    governed.plugin.provider = _echo_transport(
        governed, "x-api-key", "", url=f"https://example.invalid/{suffix}"
    )
    result = execute_topic_run(
        plan,
        transport=SimpleNamespace(request=_unexpected_request),
        resolver=CredentialResolver(environ=_lease_env("parallel")),
        writer=lambda: lambda payload: WRITTEN,
        sleep=lambda _: None,
        progress=None,
    )
    expected = ["https://api.parallel.ai/v1/search"]
    if not blocked:
        expected.append("https://api.parallel.ai/v1/extract")
    assert [request["url"] for request in governed.plugin.requests] == expected
    if case == "unsent_extract":
        assert vend_count == 3
    assert result["status_counts"] == {"ok": 1}
    assert governed.key not in repr(result) + repr(governed.plugin.requests)


@pytest.mark.parametrize("runner", ["insight", "topic"])
@pytest.mark.parametrize("failure", ["acquisition", "host", "off-table", "connect"])
def test_unsent_lease_keeps_collection_running(governed, tmp_path, monkeypatch, runner, failure):
    arm = "exa.research" if failure == "off-table" else "exa.search"
    arms = [arm, "parallel.search"]
    state_root = tmp_path / "state"
    if runner == "insight":
        _set(tmp_path)
        plan = plan_run(
            SET_ID, set_root=tmp_path, state_root=state_root, arms=arms,
            question_ids=["Q1"], today=date(2026, 11, 11), extractor_model="fake-1",
        )
        execute, qid = run, "Q1"
    else:
        plan = plan_topic_run(
            _topic(tmp_path, arms), extractor_model="fake-1", state_root=state_root,
        )
        execute, qid = execute_topic_run, "hours-01"

    env = _lease_env("parallel") | {"SEW_EXA_CREDENTIAL_LEASE": "exa-example"}
    plugin = governed.plugin
    plugin.provider = _echo_transport(governed, "x-api-key", "")
    if failure == "acquisition":
        credential = plugin.credential

        @contextmanager
        def refuse_exa(name, **options):
            if name == "exa-example":
                raise HostUnavailable("synthetic lease refusal")
            with credential(name, **options) as lease:
                yield lease

        monkeypatch.setattr(plugin, "credential", refuse_exa)
    elif failure == "connect":
        request = plugin.provider.request

        def connect(method, url, **kwargs):
            if url.startswith("https://api.exa.ai/"):
                raise urllib.error.URLError(ConnectionRefusedError())
            return request(method, url, **kwargs)

        plugin.provider = SimpleNamespace(request=connect)
    elif failure == "host":
        def get_host(_environ):
            monkeypatch.setattr("sew.host.get_host", lambda _: plugin)
            raise HostUnavailable("synthetic host outage")

        monkeypatch.setattr("sew.host.get_host", get_host)

    result = execute(
        plan,
        transport=SimpleNamespace(request=_unexpected_request),
        resolver=CredentialResolver(environ=env),
        writer=lambda: lambda payload: WRITTEN,
        sleep=lambda _: None,
        progress=None,
    )
    run_dir = Path(plan["run_dir"])
    denied_path = cell_path(run_dir, qid, arm)
    denied = json.loads(denied_path.read_text())
    ledger = json.loads((run_dir / "ledger.json").read_text())
    assert denied["status"] == denied["error_class"] == "pre_send_error"
    assert denied["cost"]["usd"] == denied.get("billed_calls", 0) == 0
    assert not denied.get("uncertain_submission")
    assert not _completed(denied_path, plan["completed_statuses"])
    assert not ledger.get("unreconciled")
    assert ledger["spent"].get(arm, 0) == 0
    assert ledger["spent"]["parallel.search"] > 0
    assert "stopped" not in result
    urls = [doc["url"] for doc in plugin.requests]
    assert urls == (["https://api.exa.ai/search"] if failure == "connect" else []) + [
        "https://api.parallel.ai/v1/search", "https://api.parallel.ai/v1/extract",
    ]


def test_agent_lane_refuses_governed_placeholder(governed, monkeypatch):
    for name, value in _lease_env("exa").items():
        monkeypatch.setenv(name, value)
    with pytest.raises(CredentialUnavailable, match="does not cover agent requests"):
        agent_lane._credential("exa-agent")
    assert not governed.plugin.argv
