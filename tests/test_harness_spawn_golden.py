"""Golden spawn surfaces for the hosted harnesses (OHM-01).

The harness registry moved every per-harness spawn decision behind one lookup.
This test pins what Claude Code and Codex are actually launched with on every
arm: the argv, the arm's spawn env, the child environment, every config file
the arm writes, and which harness arguments the arm refuses. The original
surfaces date to searchlight e02eaa1, before the registry existed. New arms add
their own surfaces to the fixture.

Regenerate only when a spawn change is intended and reviewed:

    python3 tests/test_harness_spawn_golden.py --write
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "lib" / "python") not in sys.path:
    sys.path.insert(0, str(ROOT / "lib" / "python"))

from sew.arms import PROVIDER_SERVER_NAMES, prepare_arm_spawn  # noqa: E402
from sew.harness import HarnessRunConfig, ProviderExposure  # noqa: E402
from sew.live_harness import (  # noqa: E402
    PROTOCOLS,
    child_environment,
    resolve_binary,
    run_live_harness,
)
from sew.runner import load_provider_exposures  # noqa: E402
from sew.schema import SchemaError  # noqa: E402

GOLDEN_PATH = Path(__file__).parent / "fixtures" / "harness-spawn-golden.json"
GAP_FIXTURE = Path(__file__).parent / "fixtures" / "gap"
HOSTED = ("claude-code", "codex")
SEARCH_ARMS = ("native", "no-search", *sorted(PROVIDER_SERVER_NAMES))
CODE_ARMS = ("no-search", "floor", "ceiling", "native", *sorted(PROVIDER_SERVER_NAMES))
V2_ARM = "parallel-web-v2"
V2_ENV = {"SEW_PARALLEL_WEB_API_KEY": "synthetic-credential-for-test"}

# Every option either harness's arm contract refuses today, plus options it must
# keep accepting. Probing the union pins the refusal set exactly.
FLAG_PROBES = (
    "--mcp-config",
    "--mcp-config=x.json",
    "--strict-mcp-config",
    "--allowedTools",
    "--allowed-tools",
    "--disallowedTools",
    "--disallowed-tools",
    "--tools",
    "--model",
    "--fallback-model",
    "-c",
    "-ckey=v",
    "--config",
    "--enable",
    "--search",
    "--ignore-user-config",
    "-m",
    "-p",
    "--profile",
    "--settings",
    "--setting-sources",
    "--permission-mode",
    "--add-dir",
    "--dangerously-skip-permissions",
    "--allow-dangerously-skip-permissions",
    "--sandbox",
    "-s",
    "--full-auto",
    "--yolo",
    "--dangerously-bypass-approvals-and-sandbox",
    "--ask-for-approval",
    "-a",
    "--permission-profile",
    "-P",
    "--cd",
    "-C",
    "--plugin-dir",
    "--verbose",
    "--max-turns",
    "--color",
)


def _gap_root(base: Path) -> tuple[Path, Path, str]:
    root = base / "module"
    shutil.copytree(GAP_FIXTURE, root / "catalogs" / "gap")
    task = json.loads((GAP_FIXTURE / "tasks.json").read_text(encoding="utf-8"))[0]
    wheelhouse = base / "wheelhouse"
    wheelhouse.mkdir()
    for pin in task["packages"]:
        content = pin["version"].encode()
        (wheelhouse / pin["url"].rsplit("/", 1)[1]).write_bytes(content)
        pin["sha256"] = hashlib.sha256(content).hexdigest()
    (root / "catalogs" / "gap" / "tasks.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "catalog_id": "gap-golden",
                "authoring_policy": "synthetic",
                "tasks": [task],
            }
        ),
        encoding="utf-8",
    )
    return root, wheelhouse, task["id"]


def _exposure(arm: str, *, header: bool = False) -> ProviderExposure | None:
    if arm not in PROVIDER_SERVER_NAMES:
        return None
    server: dict[str, Any] = {"command": "/opt/golden/provider-mcp", "args": ["--arm", arm]}
    if header:
        server["header_from_env"] = {"name": "X-Golden", "value": "golden-header-value"}
    return ProviderExposure(
        provider_id=arm,
        tool_name=f"golden_{arm.replace('-', '_')}_search",
        mcp_server_name=PROVIDER_SERVER_NAMES[arm],
        mcp_server_config=server,
    )


def _cases(base: Path) -> list[tuple[str, HarnessRunConfig, str]]:
    gap_root, wheelhouse, gap_task = _gap_root(base)
    manifest = yaml.safe_load((ROOT / "config" / "provider-arm-tools.yaml").read_text(encoding="utf-8"))
    v2_config = base / "v2-provider.yaml"
    v2_config.write_text(yaml.safe_dump({V2_ARM: manifest["providers"][V2_ARM]}), encoding="utf-8")
    v2_exposure = load_provider_exposures(v2_config, V2_ENV)[V2_ARM]
    cases = []
    for harness in HOSTED:
        search = HarnessRunConfig(
            harness_id=harness,  # type: ignore[arg-type]
            provider_id="native",
            task_id="current-fact-lookup-v1",
            mode="live",
            model_id="golden-model",
            env={"SEW_GOLDEN_CELL": "1"},
        )
        for arm in SEARCH_ARMS:
            cases.append(
                (
                    f"{harness}/search/{arm}",
                    replace(
                        search,
                        provider_id=arm,
                        native_search_available=arm == "native",
                        external_provider=v2_exposure if arm == V2_ARM else _exposure(arm),
                    ),
                    "account",
                )
            )
        cases.append(
            (
                f"{harness}/search/exa-header",
                replace(
                    search,
                    provider_id="exa",
                    native_search_available=False,
                    external_provider=_exposure("exa", header=True),
                ),
                "account",
            )
        )
        cases.append((f"{harness}/search/native-unpinned", replace(search, model_id=None), "account"))
        cases.append((f"{harness}/search/no-search-broker", replace(
            search, provider_id="no-search", native_search_available=False
        ), "broker"))
        code = replace(
            search,
            task_id=gap_task,
            workspace_profile=True,
            gap_module_root=gap_root,
            wheelhouse=wheelhouse,
            model_id="golden-model",
            env={
                "PATH": "/opt/golden/venv/bin:/usr/bin",
                "VIRTUAL_ENV": "/opt/golden/venv",
                "PIP_NO_INDEX": "1",
                "SEW_GOLDEN_CELL": "1",
            },
        )
        for arm in CODE_ARMS:
            cases.append(
                (
                    f"{harness}/code/{arm}",
                    replace(
                        code,
                        provider_id=arm,
                        native_search_available=arm == "native",
                        external_provider=v2_exposure if arm == V2_ARM else _exposure(arm),
                    ),
                    "account",
                )
            )
    return cases


def _normalizer(*pairs: tuple[Path, str]):
    ordered = sorted(((str(path), token) for path, token in pairs), key=lambda p: -len(p[0]))

    def normalize(value: Any) -> Any:
        if isinstance(value, str):
            for raw, token in ordered:
                value = value.replace(raw, token)
            return value
        if isinstance(value, list | tuple):
            return [normalize(item) for item in value]
        if isinstance(value, dict):
            return {normalize(k): normalize(v) for k, v in value.items()}
        return value

    return normalize


def _source_env(base: Path) -> dict[str, str]:
    source_home = base / "source-codex-home"
    source_home.mkdir(parents=True)
    (source_home / "auth.json").write_text('{"golden": "account-login"}\n', encoding="utf-8")
    return {
        "PATH": "/usr/bin:/bin",
        "HOME": str(base / "home"),
        "CODEX_HOME": str(source_home),
        "LANG": "C.UTF-8",
        "LC_ALL": "C",
        "TZ": "UTC",
        "SEW_CLAUDE_CODE_BIN": "/opt/golden/bin/claude",
        "SEW_CODEX_BIN": "/opt/golden/bin/codex",
        "UNRELATED_SESSION_VAR": "must-not-reach-child",
    }


def _surface(base: Path, key: str, config: HarnessRunConfig, auth: str) -> dict[str, Any]:
    scratch = base / "cells" / key.replace("/", "__")
    scratch.mkdir(parents=True)
    source_env = _source_env(scratch.parent / (scratch.name + "-env"))
    if config.provider_id == V2_ARM:
        source_env.update(V2_ENV)
    normalize = _normalizer(
        (scratch, "<SCRATCH>"),
        (Path(source_env["CODEX_HOME"]), "<SOURCE_CODEX_HOME>"),
        (Path(source_env["HOME"]), "<HOME>"),
        (base / "module", "<GAP_ROOT>"),
        (base / "wheelhouse", "<WHEELHOUSE>"),
    )
    surface = prepare_arm_spawn(config, scratch, source_env, harness_auth=auth)
    spawn_config = replace(
        config,
        harness_args=tuple(config.harness_args) + surface.harness_args,
        env={**config.env, **surface.env},
    )
    binary = resolve_binary(config, source_env)
    argv = PROTOCOLS[config.harness_id].argv(binary, spawn_config, scratch / "last-message.txt")
    files = {}
    for path in sorted(p for p in scratch.rglob("*") if p.is_file()):
        files[str(path.relative_to(scratch))] = {
            "mode": oct(path.stat().st_mode & 0o777),
            "text": path.read_text(encoding="utf-8"),
        }
    return normalize(
        {
            "contract": surface.contract.as_record(),
            "argv": argv,
            "surface_env": dict(surface.env),
            "child_env": dict(sorted(child_environment(spawn_config, source_env).items())),
            "mcp_config_path": str(surface.mcp_config_path),
            "files": files,
        }
    )


def _refusals(base: Path) -> dict[str, list[str]]:
    gap_root, wheelhouse, gap_task = _gap_root(base / "refusals")
    result = {}
    for harness in HOSTED:
        for workspace in (False, True):
            config = HarnessRunConfig(
                harness_id=harness,  # type: ignore[arg-type]
                provider_id="no-search",
                task_id=gap_task if workspace else "current-fact-lookup-v1",
                mode="live",
                native_search_available=False,
                workspace_profile=workspace,
                gap_module_root=gap_root if workspace else None,
                wheelhouse=wheelhouse if workspace else None,
            )
            refused = []
            for index, flag in enumerate(FLAG_PROBES):
                scratch = base / "probe" / f"{harness}-{workspace}-{index}"
                scratch.mkdir(parents=True)
                try:
                    prepare_arm_spawn(replace(config, harness_args=(flag,)), scratch, {})
                except SchemaError as exc:
                    assert "may not be overridden" in str(exc), exc
                    refused.append(flag)
            result[f"{harness}/{'code' if workspace else 'search'}"] = refused
    return result


def build_golden(base: Path) -> dict[str, Any]:
    base.mkdir(parents=True, exist_ok=True)
    # File modes are part of the surface; pin the umask so they do not depend
    # on the shell that runs the suite.
    previous = os.umask(0o022)
    try:
        return {
            "generated_from": "searchlight e02eaa1 (pre-registry)",
            "surfaces": {
                key: _surface(base, key, config, auth) for key, config, auth in _cases(base)
            },
            "refused_harness_args": _refusals(base),
        }
    finally:
        os.umask(previous)


@pytest.fixture(scope="module")
def actual(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    return build_golden(tmp_path_factory.mktemp("spawn-golden"))


@pytest.fixture(scope="module")
def golden() -> dict[str, Any]:
    return json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))


def test_golden_covers_every_hosted_harness_and_arm(golden: dict[str, Any]) -> None:
    keys = set(golden["surfaces"])
    for harness in HOSTED:
        assert {f"{harness}/search/{arm}" for arm in SEARCH_ARMS} <= keys
        assert {f"{harness}/code/{arm}" for arm in CODE_ARMS} <= keys


def test_hosted_spawn_surfaces_match_golden(
    actual: dict[str, Any], golden: dict[str, Any]
) -> None:
    assert sorted(actual["surfaces"]) == sorted(golden["surfaces"])
    for key, expected in golden["surfaces"].items():
        assert actual["surfaces"][key] == expected, key
    # Byte identity of the serialized form, not just structural equality.
    assert json.dumps(actual["surfaces"], sort_keys=True) == json.dumps(
        golden["surfaces"], sort_keys=True
    )


def test_hosted_refused_harness_args_are_unchanged(
    actual: dict[str, Any], golden: dict[str, Any]
) -> None:
    assert actual["refused_harness_args"] == golden["refused_harness_args"]


def test_claude_stdio_enabled_tools_are_only_used_for_permissions(tmp_path):
    exposure = _exposure("exa")
    server = {**exposure.mcp_server_config, "enabled_tools": ["fixture_search"]}
    config = HarnessRunConfig(
        harness_id="claude-code",
        provider_id="exa",
        task_id="current-fact-lookup-v1",
        mode="live",
        native_search_available=False,
        external_provider=replace(exposure, mcp_server_config=server),
    )
    surface = prepare_arm_spawn(config, tmp_path, {})
    assert json.loads(surface.mcp_config_path.read_text())["mcpServers"] == {
        exposure.mcp_server_name: exposure.mcp_server_config
    }
    allowed = surface.harness_args.index("--allowedTools")
    assert surface.harness_args[allowed + 1] == f"mcp__{exposure.mcp_server_name}__fixture_search"


def _credential_probe_command(name):
    return f'test -z "${{{name}+x}}" && echo credential-absent || echo credential-present'


@pytest.mark.parametrize(
    "env, expected", [({}, "credential-absent"), ({"KEY": ""}, "credential-present")]
)
def test_credential_probe_checks_variable_presence_without_python(env, expected):
    output = subprocess.check_output(
        ["/bin/sh", "-c", _credential_probe_command("KEY")], text=True, env=env
    )
    assert output.strip() == expected


def _stream_model_reply(model, block):
    """Encode one Anthropic Messages response without calling a model service."""
    tool_use = block["type"] == "tool_use"
    if tool_use:
        initial = {**block, "input": {}}
        delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
    else:
        initial = {"type": "text", "text": ""}
        delta = {"type": "text_delta", "text": block["text"]}
    events = [
        (
            "message_start",
            {
                "message": {
                    "id": "msg_probe",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [],
                    "stop_reason": None,
                    "usage": {"input_tokens": 1, "output_tokens": 0},
                }
            },
        ),
        ("content_block_start", {"index": 0, "content_block": initial}),
        ("content_block_delta", {"index": 0, "delta": delta}),
        ("content_block_stop", {"index": 0}),
        (
            "message_delta",
            {
                "delta": {"stop_reason": "tool_use" if tool_use else "end_turn"},
                "usage": {"output_tokens": 1},
            },
        ),
        ("message_stop", {}),
    ]
    return "".join(
        f"event: {kind}\ndata: {json.dumps({'type': kind, **payload})}\n\n"
        for kind, payload in events
    ).encode()


class _ProbeEndpoint(BaseHTTPRequestHandler):
    model_path: str
    def log_message(self, *_):
        pass

    def send_body(self, status, body=b"", content_type="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.send_body(405)

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if urlsplit(self.path).path == self.model_path:
            self.model_reply(request)
            return
        if self.path != "/mcp?tools=web_fetch,web_search":
            self.send_body(404)
            return
        method = request["method"]
        authorized = self.headers.get("Authorization") == f"Bearer {next(iter(V2_ENV.values()))}"
        self.server.observed.append((method, authorized))
        if not authorized:
            self.send_body(401)
            return
        if "id" not in request:
            self.send_body(202)
            return
        if method == "initialize":
            result = {
                "protocolVersion": request["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "synthetic-parallel", "version": "1"},
            }
        elif method == "tools/list":
            result = {
                "tools": [
                    {"name": name, "inputSchema": {"type": "object"}}
                    for name in ("web_fetch", "web_search")
                ]
            }
        elif method == "tools/call" and request["params"]["name"] == "web_search":
            result = {
                "content": [{"type": "text", "text": "authenticated-search-result"}]
            }
        else:
            self.send_body(400)
            return
        self.send_body(
            200,
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": request["id"],
                    "result": result,
                }
            ).encode(),
        )



@contextmanager
def _probe_server(handler, observed):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        server.observed = observed
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.skipif(
    not os.environ.get("SEW_TEST_CLAUDE_CODE_BIN") or sys.platform != "darwin",
    reason="requires an opt-in macOS Claude Code 2.1.282 installation",
)
@pytest.mark.parametrize("workspace", [False, True], ids=["search", "workspace"])
def test_claude_parallel_v2_authentication(tmp_path, workspace):
    """Run real Claude Code against authenticated MCP and scripted Messages endpoints."""
    binary = Path(os.environ["SEW_TEST_CLAUDE_CODE_BIN"]).absolute()
    assert subprocess.check_output([binary, "--version"], text=True, timeout=10).strip() == (
        "2.1.282 (Claude Code)"
    )
    key_var = next(iter(V2_ENV))
    tool = "mcp__parallel-v2__web_search"
    observed = []
    shell_output = []
    mcp_output = []
    advertised_tools = set()

    class Endpoint(_ProbeEndpoint):
        model_path = "/v1/messages"

        def model_reply(self, request):
            results = {
                block["tool_use_id"]: block.get("content")
                for message in request["messages"]
                if isinstance(message["content"], list)
                for block in message["content"]
                if block["type"] == "tool_result"
            }
            tools = {item["name"]: item for item in request.get("tools", [])}
            advertised_tools.update(name for name in tools if name.startswith("mcp__"))
            if workspace and "bash_probe" not in results:
                block = {
                    "type": "tool_use",
                    "id": "bash_probe",
                    "name": "Bash",
                    "input": {"command": _credential_probe_command(key_var)},
                }
            elif "mcp_probe" in results:
                mcp_output.append(results["mcp_probe"])
                block = {"type": "text", "text": "probe-complete"}
            else:
                if workspace:
                    shell_output.append(results["bash_probe"])
                if (
                    tools.get(tool, {}).get("defer_loading")
                    and "discover" not in results
                ):
                    block = {
                        "type": "tool_use",
                        "id": "discover",
                        "name": "ToolSearch",
                        "input": {"query": f"select:{tool}"},
                    }
                else:
                    block = {
                        "type": "tool_use",
                        "id": "mcp_probe",
                        "name": tool,
                        "input": {},
                    }
            self.send_body(
                200, _stream_model_reply(request["model"], block), "text/event-stream"
            )

    with _probe_server(Endpoint, observed) as endpoint:
        home = tmp_path / "home"
        home.mkdir()
        profile = "code" if workspace else "search"
        config = {key: cfg for key, cfg, _ in _cases(tmp_path)}[
            f"claude-code/{profile}/parallel-web-v2"
        ]
        if workspace:
            catalog = config.gap_module_root / "catalogs" / "gap" / "tasks.yaml"
            manifest = yaml.safe_load(catalog.read_text())
            task = manifest["tasks"][0]
            task.update(
                kind="control",
                family="control",
                packages=[],
                third_party_packages=[],
            )
            catalog.write_text(yaml.safe_dump(manifest))
        exposure = config.external_provider
        config = replace(
            config,
            wheelhouse=None,
            env={},
            harness_auth="account",
            model_id="claude-sonnet-4-6",
            external_provider=replace(
                exposure,
                mcp_server_config={
                    **exposure.mcp_server_config,
                    "url": f"{endpoint}/mcp?tools=web_fetch,web_search",
                },
            ),
        )
        result = run_live_harness(
            config,
            tmp_path / "runs",
            environ={
                **V2_ENV,
                "PATH": os.environ["PATH"],
                "HOME": str(home),
                "SEW_MODE": "standalone",
                "SEW_HARNESS_LIVE": "1",
                "SEW_CLAUDE_CODE_BIN": str(binary),
                "ANTHROPIC_BASE_URL": endpoint,
                "ANTHROPIC_API_KEY": "synthetic-model-key",
            },
        )

    assert ("initialize", True) in observed
    assert ("tools/list", True) in observed
    assert ("tools/call", True) in observed
    assert all(authorized for _, authorized in observed)
    assert advertised_tools == {tool, "mcp__parallel-v2__web_fetch"}
    assert "authenticated-search-result" in json.dumps(mcp_output)
    if workspace:
        assert shell_output
        for output in shell_output:
            if isinstance(output, list):
                output = "\n".join(
                    block["text"] for block in output if block["type"] == "text"
                )
            assert output.strip() == "credential-absent"
    assert result.status == "succeeded", result.failure_category


def _stream_responses_reply(model, item, turn):
    """Encode a Responses API turn for Codex without calling a model service."""
    item = {**item, "id": f"item_{turn}", "status": "completed"}
    response = {"id": f"resp_{turn}", "object": "response", "model": model}
    messages = [
        ("response.created", {"response": {**response, "status": "in_progress", "output": []}}),
        ("response.output_item.added", {"output_index": 0, "item": item}),
        ("response.output_item.done", {"output_index": 0, "item": item}),
        ("response.completed", {"response": {
            **response, "status": "completed", "output": [item],
            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
        }}),
    ]
    return "".join(
        f"event: {kind}\ndata: {json.dumps({'type': kind, 'sequence_number': seq, **payload})}\n\n"
        for seq, (kind, payload) in enumerate(messages)
    ).encode()


def _codex_probe_search(tools, functions, discovered):
    call = {"type": "function_call", "call_id": "mcp_probe", "arguments": "{}"}
    tool_name = next((name for name in functions if name.endswith("__web_search")), None)
    if tool_name:
        return {**call, "name": tool_name}
    for spec in tools:
        if spec["type"] == "namespace" and spec["name"].startswith("mcp__"):
            if any(tool["name"] == "web_search" for tool in spec["tools"]):
                return {**call, "name": "web_search", "namespace": spec["name"]}
    assert not discovered and any(spec["type"] == "tool_search" for spec in tools)
    return {
        "type": "tool_search_call", "call_id": "discover", "execution": "client",
        "arguments": {"query": "parallel web_search"},
    }


@pytest.mark.skipif(
    not os.environ.get("SEW_TEST_CODEX_BIN") or sys.platform != "darwin",
    reason="requires an opt-in macOS Codex installation",
)
@pytest.mark.parametrize("workspace", [False, True], ids=["search", "workspace"])
def test_codex_parallel_v2_authentication(tmp_path, workspace):
    """Exercise Codex's real MCP client and its native workspace shell policy."""
    binary = str(Path(os.environ["SEW_TEST_CODEX_BIN"]).absolute())
    key_var = next(iter(V2_ENV))
    observed = []
    outputs = {}

    class Endpoint(_ProbeEndpoint):
        model_path = "/v1/responses"

        def model_reply(self, request):
            inputs = request["input"]
            outputs.update({
                item["call_id"]: item["output"]
                for item in inputs
                if item["type"] == "function_call_output"
            })
            discovered = [
                tool
                for item in inputs
                if item["type"] == "tool_search_output"
                for tool in item["tools"]
            ]
            tools = [*request["tools"], *discovered]
            functions = {item["name"] for item in tools if item["type"] == "function"}
            if workspace and "shell_probe" not in outputs:
                if "exec_command" in functions:
                    shell = "exec_command"
                    args = {"cmd": _credential_probe_command(key_var), "login": False}
                else:
                    shell = "shell_command"
                    args = {"command": _credential_probe_command(key_var), "login": False}
                item = {"type": "function_call", "name": shell, "call_id": "shell_probe",
                        "arguments": json.dumps(args)}
            elif "mcp_probe" not in outputs:
                item = _codex_probe_search(tools, functions, discovered)
            else:
                item = {"type": "message", "role": "assistant", "content": [
                    {"type": "output_text", "text": "probe-complete", "annotations": []},
                ]}
            self.send_body(
                200, _stream_responses_reply(
                    request["model"], item, len(outputs) + bool(discovered)
                ),
                "text/event-stream",
            )

    with _probe_server(Endpoint, observed) as endpoint:
        home = tmp_path / "home"
        home.mkdir()
        scratch = tmp_path / "cell"
        scratch.mkdir()
        profile = "code" if workspace else "search"
        config = {key: cfg for key, cfg, _ in _cases(tmp_path)}[
            f"codex/{profile}/parallel-web-v2"
        ]
        exposure = config.external_provider
        config = replace(
            config, env={}, model_id="litellm/gpt-5.4", harness_auth="litellm",
            external_provider=replace(
                exposure,
                mcp_server_config={
                    **exposure.mcp_server_config,
                    "url": f"{endpoint}/mcp?tools=web_fetch,web_search",
                },
            ),
        )
        source_env = {
            **V2_ENV,
            "PATH": os.environ["PATH"],
            "HOME": str(home),
            "SEW_OSS_ENABLED": "1",
            "SEW_LITELLM_BASE_URL": endpoint,
            "SEW_LITELLM_API_KEY": "synthetic-model-key",
        }
        surface = prepare_arm_spawn(config, scratch, source_env, harness_auth=config.harness_auth)
        spawn = replace(config, harness_args=surface.harness_args, env={
            **surface.env, "SEW_LITELLM_API_KEY": source_env["SEW_LITELLM_API_KEY"],
        })
        last_message = scratch / "last-message.txt"
        try:
            result = subprocess.run(
                PROTOCOLS["codex"].argv(binary, spawn, last_message),
                cwd=scratch, env=child_environment(spawn, source_env),
                input="Run the authentication probe.", capture_output=True, text=True, timeout=45,
            )
        except subprocess.TimeoutExpired as exc:
            pytest.fail(
                f"Codex probe timed out with MCP requests {observed}: "
                f"{exc.stdout!r} {exc.stderr!r}"
            )

    assert result.returncode == 0, (result.stdout, result.stderr)
    assert ("initialize", True) in observed
    assert ("tools/list", True) in observed
    assert ("tools/call", True) in observed
    assert all(authorized for _, authorized in observed)
    assert "authenticated-search-result" in json.dumps(outputs["mcp_probe"])
    if workspace:
        shell_output = json.dumps(outputs["shell_probe"])
        assert "credential-absent" in shell_output
        assert "credential-present" not in shell_output
    assert last_message.read_text().strip() == "probe-complete"


if __name__ == "__main__":
    import tempfile

    if sys.argv[1:] != ["--write"]:
        raise SystemExit("usage: python3 tests/test_harness_spawn_golden.py --write")
    with tempfile.TemporaryDirectory(prefix="sew-spawn-golden-") as temporary:
        document = build_golden(Path(temporary))
    GOLDEN_PATH.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {GOLDEN_PATH.relative_to(ROOT)} ({len(document['surfaces'])} surfaces)")
