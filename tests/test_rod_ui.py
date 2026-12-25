"""The research desk's checkbox UI: static rules, served page and contracts."""

import json
import re
import shutil
import subprocess
import tomllib
from contextlib import ExitStack, closing, contextmanager
from dataclasses import replace
from fnmatch import fnmatch
from html.parser import HTMLParser
from http.client import HTTPConnection
from importlib.resources import files
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
import yaml

from sew.providers import CredentialResolver
from sew.rod import credentials as rod_credentials
from sew.rod.config import load_config
from sew.rod.deployment import Deployment
from sew.rod.desk import Desk
from sew.rod.drafts import ExpansionReply
from sew.rod.jobs import TERMINAL, encode
from sew.rod.options import catalog, evaluate
from sew.rod.request import validate_request
from sew.rod.service import UI_POLICY, listener

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "lib/python/sew/rod/static"
UI_TESTS = ROOT / "tests/rod_ui"
MIN_NODE_MAJOR = 22


def supported_node():
    # The clone proof's minimal PATH can omit the hosted runner's Node.
    for candidate in dict.fromkeys(
        (shutil.which("node"), shutil.which("node", path="/usr/local/bin"))
    ):
        if candidate is None:
            continue
        try:
            result = subprocess.run(
                [candidate, "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        version = re.fullmatch(r"v(\d+)\.\d+\.\d+", result.stdout.strip())
        if result.returncode == 0 and version and int(version[1]) >= MIN_NODE_MAJOR:
            return candidate
    return None


NODE = supported_node()
needs_node = pytest.mark.skipif(
    NODE is None,
    reason=f"Research desk browser-module tests require Node.js {MIN_NODE_MAJOR} or later",
)
ORIGIN = "https://desk.example"
QUESTION = "Which public standards describe museum lighting?"
PURE = ("links.mjs", "form.mjs", "gating.mjs", "options.mjs", "report.mjs")
ASSET_TYPES = {
    ".html": "text/html",
    ".css": "text/css",
    ".mjs": "text/javascript",
}


@pytest.fixture(autouse=True)
def no_host_keys(monkeypatch, tmp_path):
    """Host-key routes find no key, as on an offline runner."""
    absent = tmp_path / "no-host-keys"
    empty = {
        "SEW_CONFIG": str(absent / "sew.yaml"),
        "SEW_ENV_FILE": str(absent / ".env"),
    }

    class NoHostKeys(CredentialResolver):
        def __init__(self, *, environ=None, **kwargs):
            super().__init__(environ=empty if environ is None else environ, **kwargs)

    monkeypatch.setattr(rod_credentials, "CredentialResolver", NoHostKeys)


def desk_config(tmp_path, env=None, **rod):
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
            **(env or {}),
        }
    )


@contextmanager
def desk_server(cfg, **kwargs):
    with ExitStack() as stack:
        server = listener(cfg, stack)
        server.config = cfg
        server.desk = desk = Desk(cfg, **kwargs)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        host, port = server.server_address

        def call(path, headers=None):
            with closing(HTTPConnection(host, port, timeout=5)) as connection:
                connection.request("GET", path, headers=headers or {})
                result = connection.getresponse()
                return result.status, result.headers, result.read()

        try:
            yield call, f"http://{host}:{port}", desk
        finally:
            server.shutdown()
            thread.join()
            server.server_close()
            desk.close()


def static_files():
    return sorted(path for path in STATIC.iterdir() if path.is_file())


def scripts():
    return {
        path.name: path.read_text(encoding="utf-8") for path in STATIC.glob("*.mjs")
    }


def run_node(*args, stdin=None):
    result = subprocess.run(
        [NODE, *map(str, args)],
        cwd=ROOT,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-4000:]
    return result.stdout


@pytest.mark.parametrize(
    "fallback_version, expected", [("v21.7.3", None), ("v22.0.0", "fallback")]
)
def test_node_discovery_checks_versions(monkeypatch, fallback_version, expected):
    monkeypatch.setattr(
        shutil, "which", lambda _name, path=None: "old" if path is None else "fallback"
    )
    versions = {"old": "v16.20.2", "fallback": fallback_version}

    def version(argv, **kwargs):
        assert argv[1:] == ["--version"]
        return subprocess.CompletedProcess(argv, 0, stdout=versions[argv[0]] + "\n")

    monkeypatch.setattr(subprocess, "run", version)
    assert supported_node() == expected


def test_static_javascript_never_writes_markup_or_evaluates_strings():
    sources = scripts()
    assert {"app.mjs", "api.mjs", "dom.mjs", "render.mjs", *PURE} <= set(sources)
    forbidden = {
        "innerHTML": r"innerHTML",
        "outerHTML": r"outerHTML",
        "insertAdjacentHTML": r"insertAdjacentHTML",
        "document.write": r"document\s*\.\s*write",
        "eval": r"\beval\b",
        "Function constructor": r"\bFunction\s*\(",
        "string timer": r"\bset(?:Timeout|Interval)\s*\(\s*[\"'`]",
        "dynamic import": r"\bimport\s*\(",
        "browser storage": r"\b(?:localStorage|sessionStorage|indexedDB)\b",
        "cookies": r"\.cookie\b",
        "remote URL": r"\b(?:https?|wss?):\/\/",
    }
    for name, text in sources.items():
        for label, pattern in forbidden.items():
            checked = text
            if name == "app.mjs" and label == "browser storage":
                # Only the pending launch identifier slot may use tab storage.
                checked = re.sub(
                    r"window\.sessionStorage\.(?:getItem|setItem|removeItem)"
                    r"\(launchStorageKey\(\)(?=[,)])",
                    "launchStorageAccess(",
                    checked,
                )
            assert not re.search(pattern, checked), f"{name} uses {label}"
        imports = re.findall(
            r"^\s*import\b[^;]*?from\s+[\"']([^\"']+)[\"']", text, re.M
        )
        imports += re.findall(r"^\s*import\s+[\"']([^\"']+)[\"']", text, re.M)
        for specifier in imports:
            assert re.fullmatch(r"\./[a-z][a-z0-9-]*\.mjs", specifier), (
                name,
                specifier,
            )
            assert (STATIC / specifier[2:]).is_file(), (name, specifier)
    # The page wiring is the only module that reaches the browser globals.
    for name, text in sources.items():
        code = re.sub(r"(?m)^\s*//.*$", "", text)
        if name != "app.mjs":
            assert not re.search(
                r"\b(?:document|window|globalThis|navigator)\s*(?:\?\.|[.\[(])", code
            ), name
            assert not re.search(r"(?<![.\w])fetch\s*\(", code) or name == "api.mjs", (
                name
            )
    for name in PURE:
        code = re.sub(r"(?m)^\s*//.*$", "", sources[name])
        assert not re.search(
            r"\bfetch\b|\bimport\b.*(?:dom|render|api|app)\.mjs", code
        ), name


class Markup(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.tags = []
        self.inline = []
        self.stack = []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if self.stack and self.stack[-1] == tag:
            self.stack.pop()

    def handle_data(self, data):
        if self.stack and self.stack[-1] in {"script", "style"} and data.strip():
            self.inline.append(self.stack[-1])


def check_markup(text):
    markup = Markup(text)
    assert markup.inline == [], "inline script or style"
    references = []
    for tag, attrs in markup.tags:
        assert tag not in {"style", "iframe", "object", "embed", "base", "form"}, tag
        for name, value in attrs.items():
            assert not name.startswith("on"), (tag, name)
            assert name != "style", tag
            if name in {
                "src",
                "href",
                "action",
                "formaction",
                "srcset",
                "poster",
                "data",
            }:
                references.append((tag, name, value))
        if tag == "script":
            assert attrs.get("type") == "module" and attrs.get("src"), attrs
        if tag == "meta" and attrs.get("http-equiv"):
            raise AssertionError("policy belongs in the response header")
    for tag, name, value in references:
        parts = urlsplit(value)
        assert not parts.scheme and not parts.netloc, (tag, name, value)
        assert value.startswith(("/static/", "#")), (tag, name, value)
    return [value for _, _, value in references if value.startswith("/static/")]


def test_run_screen_terminal_states_match_the_desk():
    # The run screen stops polling and offers discard at these states.
    source = (STATIC / "render.mjs").read_text(encoding="utf-8")
    found = re.search(r"const TERMINAL = new Set\(\[([^\]]*)\]\)", source)
    assert found, "render.mjs no longer declares TERMINAL"
    assert set(re.findall(r'"([a-z_]+)"', found.group(1))) == set(TERMINAL)


def test_package_data_ships_every_static_file():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    patterns = project["tool"]["setuptools"]["package-data"]["sew.rod"]
    shipped = files("sew.rod").joinpath("static")
    for path in static_files():
        assert path.suffix in ASSET_TYPES, path.name
        assert any(fnmatch(f"static/{path.name}", pattern) for pattern in patterns), (
            path.name
        )
        # The installed package serves the same bytes as this checkout.
        assert shipped.joinpath(path.name).read_bytes() == path.read_bytes(), path.name
    manifest = (ROOT / "MANIFEST.in").read_text(encoding="utf-8")
    assert "recursive-include lib/python/sew/rod/static *.html *.css *.mjs" in manifest


def test_served_html_references_only_same_origin_assets_with_csp(tmp_path):
    with desk_server(desk_config(tmp_path)) as (get, _, _desk):
        status, headers, body = get("/")
        assert status == 200
        assert headers.get_content_type() == "text/html"
        policy = headers["Content-Security-Policy"]
        assert policy == UI_POLICY
        directives = dict(
            (part.split(" ", 1) + [""])[:2] for part in policy.split("; ")
        )
        assert directives["default-src"] == "'none'"
        for name in ("script-src", "style-src", "connect-src", "img-src"):
            assert directives[name] == "'self'", name
        assert directives["frame-ancestors"] == "'none'"
        assert directives["base-uri"] == "'none'"
        assert directives["form-action"] == "'none'"
        assert "unsafe" not in policy
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert headers["Cache-Control"] == "no-store"
        assert headers["Referrer-Policy"] == "no-referrer"
        assert headers["X-Frame-Options"] == "DENY"
        assert headers["Cross-Origin-Opener-Policy"] == "same-origin"
        assert headers["Cross-Origin-Resource-Policy"] == "same-origin"
        assets = check_markup(body.decode("utf-8"))
        assert "/static/app.mjs" in assets and "/static/desk.css" in assets
        pending, seen = list(assets), set()
        while pending:
            path = pending.pop()
            if path in seen:
                continue
            seen.add(path)
            status, headers, body = get(path)
            assert status == 200, path
            assert headers["Content-Security-Policy"] == UI_POLICY, path
            assert headers["Cross-Origin-Opener-Policy"] == "same-origin", path
            assert headers["Cross-Origin-Resource-Policy"] == "same-origin", path
            assert headers.get_content_type() == ASSET_TYPES[Path(path).suffix], path
            assert body == (STATIC / Path(path).name).read_bytes()
            if path.endswith(".mjs"):
                pending.extend(
                    f"/static/{name}"
                    for name in re.findall(
                        r"from\s+\"\./([a-z0-9-]+\.mjs)\"", body.decode("utf-8")
                    )
                )
        # Every module the page imports is served, and nothing else is needed.
        assert seen == {
            f"/static/{path.name}" for path in static_files() if path.suffix != ".html"
        }
        for path in (
            "/static/index.html",
            "/static/../service.py",
            "/static/%2e%2e/service.py",
            "/static/missing.mjs",
            "/static/app.js",
            "/static/APP.mjs",
            "/index.html",
            "/static/",
        ):
            assert get(path)[0] == 404, path
        assert get("/healthz")[0] == 200


def test_page_loads_before_proxy_sign_in_but_data_does_not(tmp_path):
    secret = uuid4().hex
    cfg = desk_config(
        tmp_path,
        {"DESK_UI_SECRET": secret},
        auth={"mode": "proxy-header+secret", "secret_env": "DESK_UI_SECRET"},
    )
    with desk_server(cfg) as (get, _, _desk):
        status, headers, _ = get("/")
        assert status == 200 and headers["Content-Security-Policy"] == UI_POLICY
        assert get("/static/app.mjs")[0] == 200
        for path in ("/", "/static/app.mjs"):
            assert get(path, {"Host": "untrusted.example"})[0] == 403
        status, headers, _ = get("/v1/catalog")
        assert status == 401
        assert headers["Content-Security-Policy"] != UI_POLICY


def request(kit="gtm", **fields):
    document = {
        "schema": "rod-request/v1",
        "kit": kit,
        "input": {"questions": [QUESTION]},
        "routes": ["endpoint", "search_writer"],
        "setups": ["parallel.research.pro", "exa.search"],
        "diligence": "verified",
        "retention": "standard",
        "keys": "host",
        "sharing": "private",
        "budget": {"max_usd": 3},
        **fields,
    }
    return document


def catalog_fixtures():
    base = Deployment()
    cases = [
        ("team standard", base, request()),
        ("team topic intake", base, request(input={"questions": []}, kit="general")),
        (
            "public profile",
            replace(base, profile="public"),
            request(routes=["agent", "endpoint"]),
        ),
        (
            "zdr own keys",
            base,
            request(retention="zdr", keys="byok", zdr_self_attested=[]),
        ),
        (
            "zdr self-attested",
            base,
            request(
                retention="zdr",
                keys="byok",
                zdr_self_attested=["anthropic", "exa", "openai"],
                publication_grade=True,
            ),
        ),
        ("zdr team accounts", base, request(retention="zdr", sharing="team")),
        (
            "no capture in team mode",
            replace(base, team_mode=True, kernel="host"),
            request(retention="no_capture", routes=["agent", "endpoint"]),
        ),
        (
            "disabled providers",
            replace(base, disabled_providers=frozenset({"brave", "perplexity"})),
            request(diligence="quick", setups=["brave.search"]),
        ),
        (
            "standard retention only",
            replace(base, retention_modes=("standard",)),
            request(retention="zdr", keys="byok"),
        ),
        (
            "self-attestation off",
            replace(base, byok_self_attestation=False),
            request(retention="zdr", keys="byok", zdr_self_attested=["exa"]),
        ),
    ]
    fixtures = []
    for name, deployment, document in cases:
        listing = json.loads(encode(catalog(deployment)))
        answer = json.loads(
            encode(evaluate(validate_request(document, draft=True), deployment))
        )
        form = {
            "kit": document["kit"],
            "question": "",
            "topic": False,
            "topicId": "",
            "kitFields": {},
            "neverSend": "",
            "routes": document["routes"],
            "setups": document["setups"],
            "diligence": document["diligence"],
            "publication": document.get("publication_grade", False),
            "retention": document["retention"],
            "keys": document["keys"],
            "sharing": document["sharing"],
            "selfAttested": document.get("zdr_self_attested", []),
            "maxUsd": "3",
            "draftId": None,
        }
        fixtures.append(
            {"name": name, "catalog": listing, "evaluation": answer, "form": form}
        )
        # The catalog alone, before evaluate has answered.
        fixtures.append(
            {
                "name": f"{name} (catalog)",
                "catalog": listing,
                "evaluation": None,
                "form": form,
            }
        )
    return fixtures


@needs_node
def test_every_catalog_fixture_renders_each_unavailable_reason():
    fixtures = catalog_fixtures()
    results = json.loads(
        run_node(UI_TESTS / "render_contract.mjs", stdin=json.dumps(fixtures))
    )
    assert [result["name"] for result in results] == [f["name"] for f in fixtures]
    totals = {"unavailable": 0, "basis": 0}
    for fixture, result in zip(fixtures, results):
        name, listing, answer = (
            fixture["name"],
            fixture["catalog"],
            fixture["evaluation"],
        )
        kit = listing["kits"][fixture["form"]["kit"]]
        rows = {row["option"]: row for row in result["rows"]}
        assert len(rows) == len(result["rows"]), name
        offered = {
            setup for route in kit["routes"].values() for setup in route["setups"]
        }
        assert {
            key.split(":", 1)[1] for key in rows if key.startswith("setups:")
        } == offered, name
        if answer:
            expected = {
                f"{group}:{value}": option
                for group in ("routes", "diligence", "retention", "keys", "sharing")
                for value, option in answer[group].items()
            }
            expected["publication_grade:publication_grade"] = answer[
                "publication_grade"
            ]
            assert expected.keys() <= rows.keys(), name
        for key, row in rows.items():
            group, value = key.split(":", 1)
            assert row["labelled"], (name, key)
            if group == "kit":
                assert row["available"] and not row["disabled"], (name, key)
                continue
            if group == "setups":
                option = (answer or {}).get("setups", {}).get(value) or listing[
                    "setups"
                ][value]
            elif answer:
                option = expected[key]
            else:
                assert row["available"], (name, key)
                continue
            assert row["available"] is option["available"], (name, key)
            if not option["available"]:
                totals["unavailable"] += 1
                assert option["reason"].strip(), (name, key)
                assert option["reason"] in row["text"], (name, key, row["text"])
                assert row["description"] == option["reason"], (name, key)
                # Greyed unless selected, so a selection can still be cleared.
                assert row["disabled"] is (not row["checked"]), (name, key)
            else:
                assert not row["disabled"], (name, key)
            labels = [option.get("zdr", {}).get("label")] + [
                route.get("label") for route in option.get("zdr_routes", {}).values()
            ]
            for label in filter(None, labels):
                totals["basis"] += 1
                assert label in row["text"], (name, key, label)
    assert totals["unavailable"] > 100
    assert totals["basis"] > 0


@needs_node
@pytest.mark.parametrize(
    "suite", sorted(UI_TESTS.glob("*.test.mjs")), ids=lambda path: path.name
)
def test_node_unit_suites(suite):
    assert {path.name for path in UI_TESTS.glob("*.test.mjs")} >= {
        "app.test.mjs",
        "form.test.mjs",
        "gating.test.mjs",
        "links.test.mjs",
        "options.test.mjs",
        "report.test.mjs",
        "run.test.mjs",
    }
    # The exit status covers test failures across Node reporters and color settings.
    run_node("--test", "--test-concurrency=1", suite)


@needs_node
def test_byok_only_topic_expansion_carries_the_page_keys(tmp_path):
    secret = uuid4().hex
    canary = f"rod-ui-canary-{uuid4().hex}"
    cfg = desk_config(
        tmp_path,
        {"DESK_UI_SECRET": secret},
        profile="public",
        auth={"mode": "proxy-header+secret", "secret_env": "DESK_UI_SECRET"},
    )
    seen = {}

    def expander(call):
        seen["keys"] = call.keys
        seen["key"] = call.key_scope.resolve(call.target.provider)[0]
        seen["payload"] = encode(call.payload)
        return ExpansionReply({"questions": [QUESTION]}, {"input": 60, "output": 10})

    with desk_server(cfg, expander=expander) as (_, base, desk):
        received = []
        create_topic = desk.create_topic

        def recording(owner, body):
            received.append(json.loads(encode(body)))
            return create_topic(owner, body)

        desk.create_topic = recording
        headers = {
            "Origin": ORIGIN,
            "Tailscale-User-Login": "researcher-fixture",
            "X-Rod-Proxy-Secret": secret,
        }
        result = json.loads(
            run_node(
                UI_TESTS / "expansion_client.mjs",
                stdin=json.dumps(
                    {
                        "base": base,
                        "headers": headers,
                        "key": canary,
                        "topic": "Museum lighting standards",
                    }
                ),
            )
        )
    assert result["keys"] == "byok"
    assert result["state"] == "awaiting_review" and result["reason"] is None
    assert [row["text"] for row in result["proposals"]] == [QUESTION]
    assert result["frozen"]["state"] == "frozen"
    assert result["frozen"]["frozen_set"] == result["reloaded"]["frozen_set"]
    [question] = result["frozen"]["frozen_set"]["questions"]
    assert question["text"] == QUESTION
    assert question["generated"] is True
    assert (question["id"], question["cluster"]) == ("draft0-01", "draft0")
    [body] = received
    provider = result["provider"]
    # The key arrives beside the request, never inside the topic or settings.
    assert body["byok"] == {provider: canary}
    assert body["request"]["keys"] == "byok"
    assert canary not in encode(body["topic"]) + encode(body["request"])
    assert canary not in json.dumps(result["created"])
    assert seen == {"keys": "byok", "key": canary, "payload": seen["payload"]}
    assert canary not in seen["payload"]
    for path in (tmp_path / "state").rglob("*"):
        if path.is_file():
            assert canary.encode() not in path.read_bytes(), path


@needs_node
def test_browser_reuses_real_admissions(tmp_path, monkeypatch):
    secret = uuid4().hex
    cfg = desk_config(
        tmp_path,
        {"DESK_UI_SECRET": secret},
        auth={
            "mode": "proxy-header+secret",
            "secret_env": "DESK_UI_SECRET",
            "unknown_identity": "researcher",
        },
    )

    def offline_pipeline(*args, **kwargs):
        raise RuntimeError("Provider execution is disabled in this admission test")

    expansion_calls = []

    def expander(call):
        expansion_calls.append(call)
        return ExpansionReply({"questions": [QUESTION]}, {"input": 60, "output": 10})

    with desk_server(cfg, pipeline=offline_pipeline, expander=expander) as (_, base, desk):
        monkeypatch.setenv(
            "ROD_UI_LIVE_DESK",
            json.dumps({
                "base": base,
                "question": QUESTION,
                "headers": {
                    "Origin": ORIGIN,
                    "Content-Type": "application/json",
                    "Tailscale-User-Login": "researcher-fixture",
                    "X-Rod-Proxy-Secret": secret,
                },
                "request": request(
                    kit="general",
                    routes=["endpoint"],
                    setups=["xai-grok.research"],
                    diligence="quick",
                    keys="byok",
                    budget={"max_usd": 5},
                ),
            }),
        )
        run_node(
            "--test",
            "--test-name-pattern=browser .+ real",
            UI_TESTS / "app.test.mjs",
        )
        assert len(expansion_calls) == 1
        with desk.store.lock:
            jobs = desk.store.rows("jobs")
            assert len(jobs) == 1
            assert desk.store.db.execute(
                "SELECT id FROM budget_operations WHERE operation = 'run'"
            ).fetchall() == [(jobs[0][0],)]
            topics = desk.store.rows("topics")
            assert len(topics) == 1
            assert desk.store.db.execute(
                "SELECT id FROM budget_operations WHERE operation = 'expansion'"
            ).fetchall() == [(topics[0][0],)]
