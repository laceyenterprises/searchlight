"""VENDORPRICE-01: no vendor tool may silently disappear from pricing."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from conftest import MODULE_ROOT
from sew import agent_lane
from sew.arms import PROVIDER_SERVER_NAMES
from sew.cost_model import load_price_table, vendor_call, vendor_call_cost
from sew.insight.catalog import InsightError, slots
from sew.mcp_meter import metered_server_config, parallel_search_settings
from sew.pricing_coverage import (
    configured_pricing_tools,
    pricing_coverage,
    require_pricing_parity,
    render_pricing_coverage,
)
from sew.runner import load_provider_exposures, RunnerError
from test_mcp_meter import _call, _meter, _text


REFRESH_DATE = "2026-12-06"
PROFILES = MODULE_ROOT / "config/insight/profiles"
PRICING_FIXTURE_DIR = MODULE_ROOT / "fixtures/pricing"
FIXTURES = json.loads((PRICING_FIXTURE_DIR / "vendor-calls.json").read_text())
MCP_TOOL_LISTS = json.loads((PRICING_FIXTURE_DIR / "mcp-tool-lists.json").read_text())
FIRECRAWL_DATA_TOOLS = {
    "alexandria_library_search",
    "alexandria_library_read",
    "people_company_search",
    "people_company_enrich",
    "jobs_search",
}


def _price(record):
    response = record["response"]
    return vendor_call_cost(
        vendor_call(
            provider_id=record["provider_id"],
            status=record["status"],
            ended_at=record["ended_at"],
            provider_cost=response.get("provider_cost"),
            provider_units=response.get("provider_units"),
            pricing_tier=response.get("pricing_tier"),
        ),
        load_price_table(),
    )


@pytest.mark.parametrize("fixture", FIXTURES, ids=lambda f: f["tool"])
def test_vendor_call_fixtures(tmp_path, fixture):
    record = _call(
        _meter(tmp_path, fixture["provider"]),
        fixture["tool"],
        fixture["arguments"],
        fixture["response"],
    )
    price = _price(record)
    assert record["operation"] == fixture["tool"]
    assert price["amount_usd"] == pytest.approx(fixture["expected_usd"])
    assert price["basis"] == fixture["expected_basis"]
    assert price["price_as_of"] == REFRESH_DATE
    assert price["price_source"] in {
        "https://exa.ai/pricing",
        "https://docs.parallel.ai/getting-started/pricing",
    }
    assert "example.test" not in json.dumps(record)


def test_exa_receipt_wins_and_server_default_is_observed(tmp_path, monkeypatch):
    monkeypatch.setenv("DEFAULT_SEARCH_TYPE", "instant")
    meter = _meter(tmp_path, "exa")
    fallback = _call(meter, "web_search_exa", {}, {"content": [{"type": "text", "text": "result"}]})
    assert _price(fallback)["amount_usd"] == 0.004
    ignored_type = _call(meter, "web_search_exa", {"type": "auto"}, _text({}))
    # Published 3.4.1 registerWebSearchTool accepts query/numResults only;
    # its API request uses config.defaultSearchType, even with an extra type.
    assert _price(ignored_type)["amount_usd"] == 0.004
    measured = _call(meter, "web_search_exa", {}, _text({"costDollars": {"total": 0.123}}))
    assert _price(measured)["amount_usd"] == 0.123
    assert _price(measured)["basis"] == "measured"


@pytest.mark.parametrize(
    "provider,tool,arg",
    [
        ("parallel-web", "web_search", "mode"),
    ],
)
def test_new_modes_are_unpriced(tmp_path, provider, tool, arg):
    record = _call(_meter(tmp_path, provider), tool, {arg: "new-mode"}, _text({}))
    assert record["response"]["meter"]["unpriced_reason"] == f"unrecognized_argument:{arg}"
    assert _price(record)["amount_usd"] is None


def test_parallel_missing_mode_is_explicit(tmp_path):
    record = _call(_meter(tmp_path, "parallel-web"), "web_search", {}, _text({}))
    assert record["operation"] == "web_search"
    assert record["response"]["meter"]["unpriced_reason"] == "search_mode_not_observed"


def test_parallel_connection_mode_and_count_override_call_args(tmp_path, monkeypatch):
    wrapped = metered_server_config(
        {
            "command": "npx",
            "args": [
                "mcp-remote",
                "https://search.parallel.ai/mcp-oauth?mode=basic&advanced_settings.max_results=11",
            ],
        },
        provider_id="parallel-web",
        run_id="r",
        call_dir=tmp_path,
    )
    monkeypatch.setenv(
        "SEW_METER_PARALLEL_SEARCH_CONFIG", wrapped["env"]["SEW_METER_PARALLEL_SEARCH_CONFIG"]
    )
    record = _call(
        _meter(tmp_path, "parallel-web"),
        "web_search",
        {"mode": "fast", "max_results": 5},
        _text({"results": [{}] * 11}),
    )
    assert _price(record)["amount_usd"] == pytest.approx(0.006)
    assert record["request"]["pricing_arguments"]["mode"] == "fast"
    assert record["request"]["pricing_arguments"]["max_results"] == 5
    assert record["response"]["meter"]["connection_override"] == {
        "mode": "basic",
        "max_results": 11,
    }


@pytest.mark.parametrize("transport", ["headers", "header", "header-file", "header_from_env"])
def test_parallel_header_overrides_are_secret_free(tmp_path, monkeypatch, transport):
    raw = json.dumps(
        {
            "mode": "basic",
            "advanced_settings": {"max_results": 11},
            "objective": "private-objective",
            "credential": "private-credential",
        }
    )
    config = {"command": "npx", "args": ["mcp-remote", "https://search.parallel.ai/mcp-oauth"]}
    if transport == "headers":
        config["headers"] = {"X-Parallel-Search-Config": raw}
    elif transport == "header":
        config["args"] += ["--header", "X-Parallel-Search-Config:" + raw]
    elif transport == "header-file":
        path = tmp_path / "headers.txt"
        path.write_text("Authorization: private-token\nX-Parallel-Search-Config: " + raw + "\n")
        config["args"] += ["--header-file", str(path)]
    else:
        config["header_from_env"] = {"name": "X-Parallel-Search-Config", "value": raw}
    settings = parallel_search_settings(config)
    assert settings == {"mode": "basic", "max_results": 11}
    monkeypatch.setenv("SEW_METER_PARALLEL_SEARCH_CONFIG", json.dumps(settings))
    record = _call(
        _meter(tmp_path, "parallel-web"), "web_search", {}, _text({"results": [{}] * 11})
    )
    assert _price(record)["amount_usd"] == pytest.approx(0.006)
    assert record["request"]["argument_keys"] == []
    assert record["request"]["unrecognized_argument_key_count"] == 0
    assert record["request"]["pricing_arguments"] == {}
    assert record["response"]["meter"]["connection_override"] == settings
    assert "private-" not in json.dumps(record)
    config["args"][1] += "?mode=fast&advanced_settings.max_results=5"
    assert parallel_search_settings(config) == {"mode": "fast", "max_results": 5}


@pytest.mark.parametrize("mode", [["basic"], {"mode": "basic"}])
def test_parallel_non_string_connection_mode_is_unpriced(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("SEW_METER_PARALLEL_SEARCH_CONFIG", json.dumps({"mode": mode}))
    record = _call(_meter(tmp_path, "parallel-web"), "web_search", {}, _text({}))
    assert record["response"]["meter"]["unpriced_reason"] == "connection_search_mode_unknown"
    assert record["response"]["meter"]["connection_override"] == {"mode": "<unrecognized>"}


def test_additional_results_require_a_count_and_page_counts_are_not_free(tmp_path):
    meter = _meter(tmp_path, "exa")
    unknown = _call(meter, "web_search_exa", {"numResults": 11}, {"content": []})
    assert unknown["response"]["meter"]["unpriced_reason"] == "additional_result_count_unknown"
    known = _call(meter, "web_search_exa", {"numResults": 11}, _text({"results": [{}] * 11}))
    assert _price(known)["amount_usd"] == pytest.approx(0.008)
    missing_pages = _call(meter, "web_fetch_exa", {}, _text({}))
    assert missing_pages["response"]["meter"]["unpriced_reason"] == "page_count_unknown"


def test_every_configured_provider_arm_tool_has_a_pricing_contract():
    manifest = yaml.safe_load((MODULE_ROOT / "config/provider-arm-tools.yaml").read_text())
    providers = manifest["providers"]
    assert set(providers) == set(PROVIDER_SERVER_NAMES)
    # A stdio server names a command and args; a native HTTP server names a URL.
    assert all(
        (p.get("url") or (p.get("command") and p.get("args"))) and p["enabled_tools"]
        for p in providers.values()
    )
    require_pricing_parity({p: c["enabled_tools"] for p, c in providers.items()})


def _manifest():
    return yaml.safe_load((MODULE_ROOT / "config/provider-arm-tools.yaml").read_text())


def test_firecrawl_data_tools_stay_out_of_the_allow_list():
    """SLUP-04: structured-data lookups are not web search and are billed per capability."""
    manifest = _manifest()
    for arm in ("firecrawl", "firecrawl@baseline"):
        tools = (manifest["providers"] | manifest["baseline_providers"])[arm]["enabled_tools"]
        assert not FIRECRAWL_DATA_TOOLS & set(tools)
        assert not [t for t in tools if t.startswith(("alexandria", "people_company", "jobs_"))]


@pytest.mark.parametrize(
    "arm_id,excluded,unlisted",
    [
        ("brave", {"brave_answers"}, set()),
        ("brave@baseline", set(), set()),
        (
            "firecrawl",
            FIRECRAWL_DATA_TOOLS | {
                "firecrawl_gov_search",
                "firecrawl_research_lookup_protein",
                "firecrawl_save_skill",
            },
            # 3.26.0 advertises all three. The two pins share a pricing allow-list.
            {"firecrawl_extract", "firecrawl_find_tools", "firecrawl_research_search_github"},
        ),
        ("firecrawl@baseline", set(), set()),
        ("perplexity", {"perplexity_context"}, set()),
        ("perplexity@baseline", set(), set()),
    ],
)
def test_allow_lists_match_pinned_stdio_discovery(arm_id, excluded, unlisted):
    # Regenerate with bin/capture-mcp-tool-lists as described in changes/SLUP-04.md.
    manifest = _manifest()
    snapshot = MCP_TOOL_LISTS[arm_id]
    arm = (manifest["providers"] | manifest["baseline_providers"])[arm_id]
    assert (snapshot["command"], snapshot["args"]) == (arm["command"], arm["args"])
    assert not arm.get("env"), "the capture uses default server settings"
    advertised = set(snapshot["tools"])
    enabled = set(arm["enabled_tools"])
    assert enabled - advertised == unlisted
    assert advertised - enabled == excluded


@pytest.mark.parametrize(
    "provider,excluded,search",
    [
        ("brave", "brave_answers", "brave_web_search"),
        ("firecrawl", "people_company_enrich", "firecrawl_search"),
        ("perplexity", "perplexity_context", "perplexity_search"),
    ],
)
@pytest.mark.parametrize(
    "package_spec",
    ["{pin}", "--package={pin}", "vendor@npm:{pin}", "{package}@v{version}", "{package}@latest"],
)
def test_refreshed_stdio_filters_discovery_and_calls(
    tmp_path, provider, excluded, search, package_spec
):
    arm = _manifest()["providers"][provider]
    pin = arm["args"][1]
    package, version = pin.rsplit("@", 1)
    allowed = arm["enabled_tools"]
    advertised = MCP_TOOL_LISTS[provider]["tools"]
    assert excluded in advertised
    vendor = tmp_path / "vendor.py"
    vendor.write_text(
        """import json
import sys

advertised = json.loads(sys.argv[-1])
for line in sys.stdin:
    request = json.loads(line)
    if request["method"] == "tools/list":
        result = {
            "tools": [{"name": name} for name in advertised],
            "nextCursor": "page-2",
        }
    else:
        params = request["params"]
        assert params["name"] in advertised
        assert "alexandria" not in params.get("arguments", {})
        result = {"content": [{"type": "text", "text": params["name"]}]}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
""",
        encoding="utf-8",
    )
    call_dir = tmp_path / "provider-calls"
    config = metered_server_config(
        {
            **arm,
            "command": sys.executable,
            "args": [
                str(vendor), "-y", package_spec.format(pin=pin, package=package, version=version),
                json.dumps(advertised),
            ],
        },
        provider_id=provider,
        run_id="run-1",
        call_dir=call_dir,
    )
    blocked = {2: {"name": excluded}}
    admitted = {3: {"name": search}}
    if provider == "firecrawl":
        blocked[4] = {"name": "firecrawl_scrape", "arguments": {"alexandria": {}}}
        admitted[5] = {"name": "firecrawl_scrape", "arguments": {"url": "https://example.test"}}
    requests = [{"id": 1, "method": "tools/list"}]
    requests.extend(
        {"id": call_id, "method": "tools/call", "params": params}
        for call_id, params in (blocked | admitted).items()
    )
    result = subprocess.run(
        [config["command"], *config["args"]],
        env={**os.environ, **config["env"]},
        input="".join(json.dumps({"jsonrpc": "2.0", **req}) + "\n" for req in requests),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    responses = {reply["id"]: reply for reply in map(json.loads, result.stdout.splitlines())}
    assert responses[1]["result"] == {
        "tools": [{"name": name} for name in advertised if name in allowed],
        "nextCursor": "page-2",
    }
    for call_id in blocked:
        assert responses[call_id]["error"]["code"] == -32602
    for call_id, params in admitted.items():
        assert responses[call_id]["result"]["content"][0]["text"] == params["name"]
    records = [json.loads(path.read_text()) for path in call_dir.glob("*-*.json")]
    assert sorted(record["operation"] for record in records) == sorted(
        params["name"] for params in admitted.values()
    )


@pytest.mark.parametrize("provider", ["brave", "firecrawl", "perplexity"])
@pytest.mark.parametrize("prefix", ["", "--package="])
def test_refreshed_stdio_requires_relay_but_baseline_can_fall_back(
    tmp_path, monkeypatch, provider, prefix
):
    from sew import mcp_meter

    monkeypatch.setattr(mcp_meter, "_core", lambda: None)
    manifest = _manifest()
    arm = manifest["providers"][provider]
    with pytest.raises(RuntimeError, match="tool restriction requires the MCP relay"):
        metered_server_config(
            {**arm, "args": ["-y", prefix + arm["args"][1]]},
            provider_id=provider,
            run_id="run-1",
            call_dir=tmp_path,
        )
    assert metered_server_config(
        manifest["baseline_providers"][f"{provider}@baseline"],
        provider_id=provider,
        run_id="run-1",
        call_dir=tmp_path,
    ) is None


@pytest.mark.parametrize(
    "command,args",
    [
        ("/opt/homebrew/bin/npx", ["-y", "{pin}"]),
        (r"C:\Program Files\nodejs\npx.cmd", ["-y", "{pin}"]),
        (r"C:\Program Files\nodejs\npx.CMD", ["-y", "{pin}"]),
        ("/opt/homebrew/bin/npm", ["exec", "--yes", "--", "{pin}"]),
        ("npx", ["-y", "-p", "{pin}", "firecrawl-mcp"]),
        ("npx", ["-y", "--package={pin}", "firecrawl-mcp"]),
        ("npm", ["exec", "--yes", "--package={pin}", "--", "firecrawl-mcp"]),
    ],
)
def test_firecrawl_distinguishes_baseline_and_refreshed_npm_launches(
    tmp_path, monkeypatch, command, args
):
    from sew import mcp_meter

    manifest = _manifest()
    baseline = manifest["baseline_providers"]["firecrawl@baseline"]["args"][1]
    refreshed = manifest["providers"]["firecrawl"]["args"][1]
    argv = ["--provider", "firecrawl", "--run-id", "r", "--call-dir", str(tmp_path), "--", command]
    monkeypatch.setattr(mcp_meter, "serve", lambda _, meter: type(meter))
    for pin, meter_type in [
        (baseline, mcp_meter.CallMeter),
        (refreshed, mcp_meter.ArmCallMeter),
    ]:
        assert mcp_meter.main([*argv, *(arg.format(pin=pin) for arg in args)]) is meter_type

    monkeypatch.setattr(mcp_meter, "_core", lambda: None)
    baseline_config = {
        "command": command,
        "args": [arg.format(pin=baseline) for arg in args],
    }
    assert (
        metered_server_config(
            baseline_config, provider_id="firecrawl", run_id="r", call_dir=tmp_path
        )
        is None
    )


@pytest.mark.parametrize(
    "config",
    [
        {"command": "npx", "args": ["https://example.test/vendor.tgz"]},
        {"command": "npx", "args": ["github:example/vendor"]},
        {"command": "sh", "args": ["-c", "npx -y firecrawl-mcp"]},
        {"command": "firecrawl-mcp"},
        {"command": "node", "args": ["node_modules/firecrawl-mcp/dist/index.js"]},
        {"command": "bunx", "args": ["firecrawl-mcp@3.26.0"]},
        pytest.param(
            {"command": r"wrap\npx", "args": ["firecrawl-mcp@3.26.0"]},
            marks=pytest.mark.skipif(os.name == "nt", reason="POSIX filename semantics"),
        ),
        {"command": "pnpm", "args": ["dlx", "firecrawl-mcp@3.26.0"]},
        {"command": "npx", "args": ["--package=firecrawl-mcp@3.26.0", "other"]},
        {
            "command": "npx",
            "args": ["-p", "firecrawl-mcp@3.26.0", "-p", "other", "firecrawl-mcp"],
        },
    ],
)
def test_unverified_firecrawl_launch_requires_relay(tmp_path, monkeypatch, config):
    from sew import mcp_meter

    monkeypatch.setattr(mcp_meter, "_core", lambda: None)
    with pytest.raises(RuntimeError, match="firecrawl tool restriction requires the MCP relay"):
        metered_server_config(config, provider_id="firecrawl", run_id="r", call_dir=tmp_path)


@pytest.mark.parametrize("config,diagnostic", [
    ({"url": "https://example.test/mcp"}, "stdio command"),
    ({"command": "npx", "args": ("firecrawl-mcp",)}, "stdio args list"),
    ({"command": "npx", "args": "firecrawl-mcp"}, "stdio args list"),
])
def test_restricted_provider_requires_valid_stdio_config(config, diagnostic):
    from sew.mcp_meter import validate_tool_relay

    with pytest.raises(ValueError, match=f"restricted firecrawl package requires a {diagnostic}"):
        validate_tool_relay("firecrawl", config, check_availability=False)


def test_provider_config_does_not_wrap_internal_pricing_errors(tmp_path, monkeypatch):
    from sew import pricing_coverage

    def fail(*_args, **_kwargs):
        raise NotImplementedError("internal pricing failure")

    monkeypatch.setattr(pricing_coverage, "require_pricing_parity", fail)
    config = tmp_path / "mcp.yaml"
    config.write_text("exa:\n  command: npx\n  args: [exa-mcp-server]\n")
    with pytest.raises(NotImplementedError, match="internal pricing failure"):
        load_provider_exposures(config, {})


@pytest.mark.parametrize(
    "command,args",
    [
        ("npx", ["--package=@brave/brave-search-mcp-server@2.2.0"]),
        ("/opt/homebrew/bin/brave-search-mcp-server", []),
        ("/opt/brave-search-mcp-server/bin/server", []),
        ("npx", ["alias@npm:@brave/brave-search-mcp-server@2.2.0"]),
        ("sh", ["-c", "npx -y @brave/brave-search-mcp-server@2.2.0"]),
        (
            "npx",
            [
                "https://registry.npmjs.org/@brave%2Fbrave-search-mcp-server/-/server.tgz"
            ],
        ),
    ],
)
def test_restricted_package_cannot_launch_under_another_provider(
    tmp_path, capsys, command, args
):
    from sew import mcp_meter

    config = {"command": command, "args": args}
    message = "package requires the brave provider ID"
    with pytest.raises(ValueError, match=message):
        metered_server_config(config, provider_id="exa", run_id="run-1", call_dir=tmp_path)
    with pytest.raises(SystemExit) as exited:
        mcp_meter.main(
            [
                "--provider",
                "exa",
                "--run-id",
                "run-1",
                "--call-dir",
                str(tmp_path),
                "--",
                command,
                *args,
            ]
        )
    assert exited.value.code == 2
    assert message in capsys.readouterr().err


def test_provider_guard_allows_restricted_names_inside_longer_tokens():
    from sew.mcp_meter import validate_tool_relay

    validate_tool_relay(
        "exa",
        {
            "command": "npx",
            "args": ["-y", "exa-mcp-server@3.4.1", "--log-dir", "/var/log/perplexity-mcp-compare"],
        },
    )


@pytest.mark.parametrize(
    "content,diagnostic",
    [
        (None, "cannot read"),
        ("", "expected a provider arm manifest mapping"),
        ("providers: [", "invalid document"),
        ("baseline_providers: []", "baseline_providers must be a mapping"),
        (
            "baseline_providers:\n  firecrawl@baseline:\n    command: npx\n"
            "    args: [-y, 'firecrawl-mcp@3.26.0']\nproviders: []",
            "firecrawl needs an enabled_tools list",
        ),
    ],
)
def test_bad_arm_manifest_refuses_provider_config_and_relay(
    tmp_path, monkeypatch, capsys, content, diagnostic
):
    from sew import catalog, mcp_meter

    manifest = tmp_path / "config/provider-arm-tools.yaml"
    manifest.parent.mkdir()
    if content is not None:
        manifest.write_text(content)
    monkeypatch.setattr(catalog, "module_root", lambda: tmp_path)
    config = tmp_path / "mcp.yaml"
    config.write_text(
        "firecrawl:\n  command: npx\n  args: [-y, 'firecrawl-mcp@3.26.0']\n"
    )
    with pytest.raises(RunnerError, match=diagnostic) as error:
        load_provider_exposures(config, {})
    assert str(manifest) in str(error.value)
    with pytest.raises(SystemExit) as exited:
        mcp_meter.main(
            [
                "--provider",
                "firecrawl",
                "--run-id",
                "run-1",
                "--call-dir",
                str(tmp_path),
                "--",
                "npx",
                "-y",
                "firecrawl-mcp@3.26.0",
            ]
        )
    assert exited.value.code == 2
    error_output = capsys.readouterr().err
    assert str(manifest) in error_output
    assert diagnostic in error_output


def test_provider_config_checks_real_pricing_without_relay(tmp_path, monkeypatch):
    from sew import mcp_meter

    monkeypatch.setattr(mcp_meter, "_core", lambda: None)
    config = tmp_path / "mcp.yaml"
    config.write_text(
        "firecrawl:\n  command: npx\n  args: [-y, 'firecrawl-mcp@3.42.0']\n"
        "  enabled_tools: [firecrawl_search]\n"
    )
    assert set(load_provider_exposures(config, {})) == {"firecrawl"}
    config.write_text(config.read_text().replace("firecrawl_search", "unknown_tool"))
    with pytest.raises(
        RunnerError, match="pricing parity missing: firecrawl:unknown_tool"
    ):
        load_provider_exposures(config, {})


def test_retired_baseline_requires_tool_filter(tmp_path, monkeypatch):
    from sew import catalog, mcp_meter

    manifest = tmp_path / "config/provider-arm-tools.yaml"
    manifest.parent.mkdir()
    manifest.write_text("providers:\n  firecrawl:\n    enabled_tools: [firecrawl_search]\n")
    monkeypatch.setattr(catalog, "module_root", lambda: tmp_path)
    monkeypatch.setattr(mcp_meter, "_core", lambda: None)
    config = {"command": "npx", "args": ["-y", "firecrawl-mcp@3.26.0"]}
    with pytest.raises(
        RuntimeError, match="firecrawl tool restriction requires the MCP relay"
    ):
        metered_server_config(config, provider_id="firecrawl", run_id="r", call_dir=tmp_path)


def test_unrecognized_baseline_keeps_refreshed_arm_available(tmp_path, monkeypatch):
    from sew import catalog, mcp_meter

    manifest = tmp_path / "config/provider-arm-tools.yaml"
    manifest.parent.mkdir()
    manifest.write_text(
        "baseline_providers:\n"
        "  firecrawl@baseline:\n"
        "    command: npx\n"
        "    args: [-y, 'firecrawl-mcp@latest']\n"
        "providers:\n"
        "  firecrawl:\n"
        "    enabled_tools: [firecrawl_search]\n"
    )
    monkeypatch.setattr(catalog, "module_root", lambda: tmp_path)
    refreshed = {"command": "npx", "args": ["-y", "firecrawl-mcp@3.42.0"]}
    mcp_meter.validate_tool_relay("firecrawl", refreshed, check_availability=False)

    monkeypatch.setattr(mcp_meter, "_core", lambda: None)
    for config in (refreshed, {**refreshed, "args": ["-y", "firecrawl-mcp@latest"]}):
        with pytest.raises(RuntimeError, match="firecrawl tool restriction requires the MCP relay"):
            mcp_meter.validate_tool_relay("firecrawl", config)


def test_pins_are_refreshed_and_baselines_keep_the_previous_pins_and_allow_lists():
    manifest = _manifest()
    arms, baselines = manifest["providers"], manifest["baseline_providers"]
    pins = {
        "brave": ("@brave/brave-search-mcp-server@2.2.0", "@brave/brave-search-mcp-server@2.1.4"),
        "exa": ("exa-mcp-server@3.5.1", "exa-mcp-server@3.4.1"),
        "firecrawl": ("firecrawl-mcp@3.42.0", "firecrawl-mcp@3.26.0"),
        "parallel-web": ("mcp-remote@0.17.4", "mcp-remote@0.14.3"),
        "perplexity": ("@perplexity-ai/mcp-server@1.5.0", "@perplexity-ai/mcp-server@1.3.0"),
    }
    assert arms["tavily"]["args"] == ["-y", "tavily-mcp@0.2.22"]
    assert set(baselines) == {f"{arm}@baseline" for arm in pins}
    for arm, (new, old) in pins.items():
        assert new in arms[arm]["args"] and old not in arms[arm]["args"]
        baseline = baselines[f"{arm}@baseline"]
        assert old in baseline["args"] and new not in baseline["args"]
        # Only the pin differs: same command, same remaining args, same allow-list.
        assert baseline["command"] == arms[arm]["command"]
        assert [new if a == old else a for a in baseline["args"]] == arms[arm]["args"]
        assert baseline["enabled_tools"] == arms[arm]["enabled_tools"]
    require_pricing_parity({a: c["enabled_tools"] for a, c in arms.items()})


def test_baseline_arms_render_with_the_old_pins():
    spec = importlib.util.spec_from_file_location(
        "build_site", MODULE_ROOT / "scripts" / "build_site.py"
    )
    site = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(site)
    packages = {c["label"]: c["package"] for c in site.arm_configs()}
    assert packages["Brave"] == "@brave/brave-search-mcp-server@2.2.0"
    assert packages["Brave (baseline)"] == "@brave/brave-search-mcp-server@2.1.4"
    assert packages["Exa (baseline)"] == "exa-mcp-server@3.4.1"
    assert packages["Firecrawl (baseline)"] == "firecrawl-mcp@3.26.0"
    assert packages["Parallel (baseline)"] == "mcp-remote@0.14.3"
    assert packages["Perplexity (baseline)"] == "@perplexity-ai/mcp-server@1.3.0"
    assert "Tavily (baseline)" not in packages


def test_parity_gate_rejects_a_missing_rule_and_accepts_documented_receipts():
    with pytest.raises(ValueError, match="exa:web_search_exa"):
        require_pricing_parity({"exa": ["web_search_exa"]}, {"exa": {"other_tool": {}}})
    require_pricing_parity(
        {"exa": ["web_search_exa"]}, {}, {"exa": {"web_search_exa": "response.costDollars.total"}}
    )


def test_arm_config_cannot_enable_a_tool_without_a_pricing_contract(tmp_path):
    path = tmp_path / "mcp.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "exa": {
                    "command": "npx",
                    "args": ["exa-mcp-server@3.5.1"],
                    "env": {"ENABLED_TOOLS": "${TOOLS_SELECTION}"},
                }
            }
        )
    )
    with pytest.raises(RunnerError, match="pricing parity missing: exa:new_tool"):
        load_provider_exposures(path, {"TOOLS_SELECTION": "web_search_exa,new_tool"})
    assert "exa" in load_provider_exposures(
        path, {"TOOLS_SELECTION": "web_search_exa,web_fetch_exa"}
    )


def test_discovery_reports_missing_pricing_without_publishing_unknown_names(tmp_path):
    meter = _meter(tmp_path, "exa")
    meter.client_message({"id": 1, "method": "tools/list"})
    meter.server_message(
        {
            "id": 1,
            "result": {
                "tools": [
                    {"name": "web_search_exa"},
                    {"name": "sensitive-new-tool"},
                ]
            },
        }
    )
    availability = json.loads((tmp_path / "provider-calls/availability.json").read_text())
    assert availability["pricing_missing_tools_n"] == 1
    assert "sensitive-new-tool" not in json.dumps(availability)
    for request_id, names in [(2, ["sensitive-new-tool"]), (3, ["another-private-tool"])]:
        meter.client_message({"id": request_id, "method": "tools/list"})
        meter.server_message({"id": request_id, "result": {"tools": [{"name": n} for n in names]}})
    availability = json.loads((tmp_path / "provider-calls/availability.json").read_text())
    assert availability["pricing_missing_tools_n"] == 2
    assert "private-tool" not in json.dumps(availability)
    assert "sensitive-new-tool" not in json.dumps(availability)


def test_coverage_counts_calls_even_without_model_tokens_and_flags_missing_metering(tmp_path):
    records = []
    for i, args in enumerate(({"mode": "fast"}, {})):
        record = _call(_meter(tmp_path, "parallel-web"), "web_search", args, _text({}))
        path = tmp_path / f"call-{i}.json"
        path.write_text(json.dumps(record))
        records.append(path.name)
    (tmp_path / "run.json").write_text(json.dumps({"provider_call_refs": records}))
    row = SimpleNamespace(provider_id="parallel-web", run_id="run-1", run_dir=tmp_path)
    coverage = pricing_coverage([row], load_price_table())
    own = coverage["parallel-web"]
    assert own["priced_n"] == own["unpriced_n"] == 1
    assert own["coverage"] == 0.5
    assert own["lower_bound"] is True
    assert own["unpriced_reasons"] == {"search_mode_not_observed": 1}
    assert "1/2" in render_pricing_coverage(coverage)
    assert (
        pricing_coverage(
            [SimpleNamespace(provider_id="exa", run_id="missing", run_dir=None)], load_price_table()
        )["exa"]["coverage"]
        is None
    )


@pytest.mark.parametrize(
    "provider,tool,arg,args",
    [
        ("exa", "web_search_exa", "numResults", {}),
        ("parallel-web", "web_search", "max_results", {"mode": "fast"}),
    ],
)
@pytest.mark.parametrize("limit", [25, 0, -1, True, None, "private-limit", 25.5])
def test_result_limit_evidence_survives_unpriced_calls(tmp_path, provider, tool, arg, args, limit):
    record = _call(_meter(tmp_path, provider), tool, {**args, arg: limit}, _text({}))
    request = record["request"]
    assert arg in request["argument_keys"]
    assert request["unrecognized_argument_key_count"] == 0
    assert request["pricing_arguments"][arg] == (
        limit if type(limit) is int and limit > 0 else "<unrecognized>"
    )
    assert "private-limit" not in json.dumps(record)
    assert record["response"]["meter"]["unpriced_reason"] == (
        "additional_result_count_unknown" if limit == 25 else "invalid_result_limit"
    )
    default = _call(_meter(tmp_path, provider), tool, args, _text({}))
    assert arg not in default["request"]["pricing_arguments"]


@pytest.mark.parametrize("disabled", ["web_search_exa", None, {}, [1]])
def test_disabled_tools_requires_a_list(disabled):
    with pytest.raises(ValueError, match="disabled_tools must be a list"):
        configured_pricing_tools("exa", {"disabled_tools": disabled})
    assert configured_pricing_tools("exa", {"disabled_tools": ["web_search_exa"]}) == [
        "web_fetch_exa"
    ]


@pytest.mark.parametrize(
    "registry", ["missing", "corrupt", "core-unavailable", "provider-absent", "provider-empty"]
)
def test_unavailable_tariffs_have_a_distinct_admission_error(tmp_path, monkeypatch, registry):
    from sew import mcp_meter

    if registry == "core-unavailable":
        monkeypatch.setattr(mcp_meter, "_core", lambda: None)
    elif registry not in ("provider-absent", "provider-empty"):
        path = tmp_path / "tariffs.yaml"
        if registry == "corrupt":
            path.write_text("providers: [")
        monkeypatch.setattr(mcp_meter, "default_tariffs_path", lambda: path)
    tariffs = (
        {"brave": {}}
        if registry == "provider-absent"
        else {"exa": {}}
        if registry == "provider-empty"
        else None
    )
    with pytest.raises(ValueError, match="pricing tariff registry unavailable for: exa"):
        require_pricing_parity({"exa": ["web_search_exa"]}, tariffs)


@pytest.mark.parametrize("count", ["²", "٢", "0", "-1", "9" * 5000])
def test_parallel_malformed_counts_do_not_crash_wrapper(tmp_path, count):
    config = {
        "command": "npx",
        "args": [
            "mcp-remote",
            "https://[broken",
            "https://search.parallel.ai/mcp-oauth?mode=fast&advanced_settings.max_results=" + count,
        ],
    }
    wrapped = metered_server_config(
        config, provider_id="parallel-web", run_id="r", call_dir=tmp_path
    )
    assert json.loads(wrapped["env"]["SEW_METER_PARALLEL_SEARCH_CONFIG"]) == {
        "mode": "fast",
        "max_results": "<unrecognized>",
    }


def test_exa_malformed_authority_does_not_hide_valid_selection():
    config = {"args": ["https://[broken", "https://mcp.exa.ai?tools=web_search_exa,new_tool"]}
    assert configured_pricing_tools("exa", config) == ["web_search_exa", "new_tool"]
    with pytest.raises(ValueError, match="pricing parity missing: exa:new_tool"):
        require_pricing_parity({"exa": configured_pricing_tools("exa", config)})


@pytest.mark.parametrize(
    "change,observed",
    [
        ({}, True),
        ({"schema_version": 2}, False),
        ({"provider_id": "exa"}, False),
        ({"run_id": "copied-run"}, False),
        ({"observed": False}, False),
    ],
)
def test_discovery_coverage_requires_observed_matching_identity(tmp_path, change, observed):
    _meter(tmp_path, "parallel-web")
    path = tmp_path / "provider-calls/availability.json"
    discovery = json.loads(path.read_text())
    discovery.update(pricing_missing_tools_n=3, **change)
    path.write_text(json.dumps(discovery))
    row = SimpleNamespace(provider_id="parallel-web", run_id="run-1", run_dir=tmp_path)
    coverage = pricing_coverage([row], load_price_table())["parallel-web"]
    assert coverage["missing_tool_rules_n"] == (3 if observed else 0)
    assert coverage["unobserved_cells_n"] == (0 if observed else 1)


# SLUP-01: price-table refresh.

# These APIs use params.model to select a vendor product or tier.
VENDOR_MODEL_SELECTORS = {
    ("brave", "answers"),
    ("brave", "research"),
    ("firecrawl", "research"),
    ("tavily", "research"),
}


def _cli_models(cli, path):
    if not isinstance(cli, list) or not all(isinstance(arg, str) for arg in cli):
        raise InsightError(f"{path}: params.cli must be a list of strings")
    if not cli:
        return
    executable = Path(cli[0]).name
    command = cli[1:]
    if executable in {"env", "npx", "uv"}:
        for index, part in enumerate(command):
            if part == "--":
                break
            if Path(part).name == "codex":
                executable = "codex"
                command = command[index + 1:]
                break
    args = iter(command)
    for arg in args:
        if arg == "--":
            break
        if arg == "--model" or (executable == "codex" and arg == "-m"):
            model = next(args, "")
        elif arg.startswith("--model="):
            model = arg.removeprefix("--model=")
        elif executable == "codex" and arg.startswith("-m"):
            model = arg.removeprefix("-m").removeprefix("=")
        elif executable == "codex" and (
            arg in {"-c", "--config"} or arg.startswith(("--config=", "-cmodel="))
        ):
            override = next(args, "") if arg in {"-c", "--config"} else (
                arg.removeprefix("--config=") if arg.startswith("--config=") else arg[2:]
            )
            key, _, value = override.partition("=")
            if key.strip() != "model":
                continue
            model = value.strip()
            if len(model) >= 2 and model[0] == model[-1] and model[0] in "\"'":
                model = model[1:-1]
        else:
            continue
        if not model.strip() or model.startswith("-"):
            raise InsightError(f"{path}: params.cli option {arg!r} requires a model ID")
        yield model


def _profile_price_needs(directory):
    """Check each insight profile's filename and collect its pricing needs."""
    needs = set()
    for path in sorted(directory.glob("*.json")):
        if path.name.startswith("_"):
            continue
        identity = path.stem.split(".", 2)[:2]
        if len(identity) != 2 or not all(identity):
            raise InsightError(f"{path}: expected a profile filename of <arm>.<operation>[.<variant>].json")
        try:
            profile = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise InsightError(f"cannot load {path}: {exc}") from exc
        if not isinstance(profile, dict):
            raise InsightError(f"{path} must hold a JSON object")
        arm, operation = profile.get("arm"), profile.get("operation")
        if [arm, operation] != identity:
            raise InsightError(
                f"{path}: arm and operation must match the profile filename "
                f"(got arm={arm!r}, operation={operation!r})"
            )
        params = profile.get("params")
        if not isinstance(params, dict):
            raise InsightError(f"{path}: params must be an object")
        models = []
        if "model" in params:
            model = params["model"]
            if not isinstance(model, str):
                raise InsightError(f"{path}: params.model must be a string")
            parallel_responses = (arm, operation, model) == ("parallel", "research", "parallel")
            # The Grok CLI selector is billed through the subscription. Its
            # receipt reports the underlying model separately.
            grok_subscription = (
                arm == "grok-native" and operation in {"search", "research"}
                and profile.get("harness") == "grok" and model == "grok-build"
            )
            if (arm, operation) not in VENDOR_MODEL_SELECTORS and not (
                parallel_responses or grok_subscription
            ):
                models.append(model)
        models.extend(_cli_models(params.get("cli", []), path))
        # Placeholder values resolve from the run configuration.
        needs.update(("model", model) for model in models if not slots(model))
        if arm == "exa" and "effort" in params:
            effort = params["effort"]
            if not isinstance(effort, str):
                raise InsightError(f"{path}: params.effort must be a string")
            if operation == "research" and effort == "auto":
                # Auto is usage-metered. A missing receipt falls back to the
                # reserved cap, so this profile has no flat per-request tariff.
                budget = params.get("budget")
                cap = budget.get("maxCostDollars") if isinstance(budget, dict) else None
                assert type(cap) in (int, float) and 0 < cap < float("inf"), (
                    f"{path}: metered Exa Auto requires a positive budget.maxCostDollars"
                )
                assert profile.get("est_cost_usd_per_question") == cap, (
                    f"{path}: metered Exa Auto must reserve its vendor cap"
                )
            else:
                needs.add(("exa", f"agent:{effort}"))
        for price_arm, field, vendor, tariff in (
            ("exa", "type", "exa", "search"),
            ("parallel", "processor", "parallel-web", "task"),
            ("parallel", "mode", "parallel-web", "search"),
            ("perplexity", "search_type", "perplexity", "search"),
        ):
            if arm == price_arm and field in params:
                value = params[field]
                if not isinstance(value, str):
                    raise InsightError(f"{path}: params.{field} must be a string")
                needs.add((vendor, f"{tariff}:{value}"))
        if arm == "brave" and operation in {"answers", "research"}:
            needs.add(("brave-answers", "answers:request"))
        tool_vendor = {
            "xai-grok": "xai", "gemini-grounding": "gemini", "gemini": "gemini",
            "openai-responses": "openai",
        }.get(arm)
        if tool_vendor is None:
            continue
        tools = params.get("tools", [])
        if not isinstance(tools, list):
            raise InsightError(f"{path}: params.tools must be a list")
        for index, tool in enumerate(tools):
            if not isinstance(tool, dict) or not isinstance(tool.get("type"), str):
                raise InsightError(f"{path}: params.tools[{index}] must be an object with a string type")
            needs.add((tool_vendor, tool["type"]))
    return needs


def test_every_model_and_tool_a_profile_names_has_a_price_row():
    table = load_price_table()
    needs = _profile_price_needs(PROFILES)
    assert ("model", "claude-opus-5-5") in needs and ("xai", "web_search") in needs
    assert ("exa", "agent:high") in needs and ("parallel-web", "task:ultra") in needs
    missing = [
        need
        for need in sorted(needs)
        if (need[0] == "model" and need[1] not in table.models)
        or (need[0] != "model" and need[1] not in table.vendors[need[0]]["usd_per_request"])
    ]
    assert missing == []
    # The Perplexity high effort runs gpt-6.1-terra inside the vendor's API; the
    # extractor for the insight bakeoff is claude-sonnet-5-5.
    assert {"gpt-6.1-terra", "claude-sonnet-5-5"} <= set(table.models)


@pytest.mark.parametrize(
    "arm,operation,params",
    [
        ("claude-native", "research", {"model": "mistral/example-model"}),
        ("new-provider", "research", {"model": "mistral/example-model"}),
        ("codex-native", "search", {"cli": ["codex", "exec", "--model", "mistral/example-model"]}),
        ("codex-native", "search", {"cli": ["codex", "exec", "-m", "mistral/example-model"]}),
        ("codex-native", "search", {"cli": ["codex", "exec", "-mmistral/example-model"]}),
        ("claude-native", "search", {"cli": ["claude", "--model=mistral/example-model"]}),
        ("new-provider", "search", {"cli": ["gemini", "--model", "mistral/example-model"]}),
        ("new-provider", "search", {"cli": ["env", "codex", "exec", "--model=mistral/example-model"]}),
        ("codex-native", "search", {"cli": ["env", "codex", "exec", "-m", "mistral/example-model"]}),
        ("codex-native", "search", {"cli": ["codex", "exec", "-c", 'model="mistral/example-model"']}),
        ("codex-native", "search", {"cli": ["codex", "exec", "--config=model='mistral/example-model'"]}),
        ("tavily", "search", {"model": "mistral/example-model"}),
    ],
)
def test_profile_price_needs_includes_models_with_unfamiliar_ids(tmp_path, arm, operation, params):
    profile = {"arm": arm, "operation": operation, "params": params}
    (tmp_path / f"{arm}.{operation}.json").write_text(json.dumps(profile))
    assert _profile_price_needs(tmp_path) == {("model", "mistral/example-model")}


@pytest.mark.parametrize(
    "arm,operation,params,expected",
    [
        ("tavily", "research", {"model": "pro"}, set()),
        ("new-provider", "search", {"tools": ["web_search"]}, set()),
        ("firecrawl", "research", {"model": "spark-2"}, set()),
        ("brave", "research", {"model": "brave"}, {("brave-answers", "answers:request")}),
        ("parallel", "research", {"model": "parallel"}, set()),
        ("xai-grok", "research", {"model": "grok-build"}, {("model", "grok-build")}),
        ("brave", "answers", {"model": "brave"}, {("brave-answers", "answers:request")}),
        ("claude-native", "research", {"model": "{{EXTRACTOR_MODEL}}"}, set()),
        ("codex-native", "search", {"cli": ["codex", "exec", "--model", "{{CODEX_MODEL}}"]}, set()),
        ("codex-native", "search", {"cli": ["codex", "exec", "-m", "{{CODEX_MODEL}}"]}, set()),
        ("claude-native", "search", {"cli": ["claude", "--model={{EXTRACTOR_MODEL}}"]}, set()),
        ("new-provider", "search", {"cli": ["python", "-m", "searchlight.runner"]}, set()),
        ("new-provider", "search", {"cli": ["uv", "run", "-m", "searchlight.runner"]}, set()),
        ("codex-native", "search", {"cli": ["codex", "exec", "--", "--model=prompt"]}, set()),
    ],
)
def test_profile_price_needs_exempts_vendor_selectors_and_placeholders(
    tmp_path, arm, operation, params, expected
):
    profile = {"arm": arm, "operation": operation, "params": params}
    (tmp_path / f"{arm}.{operation}.json").write_text(json.dumps(profile))
    assert _profile_price_needs(tmp_path) == expected


@pytest.mark.parametrize("model", [None, ["model"], {"id": "model"}])
def test_profile_price_needs_rejects_non_string_models(tmp_path, model):
    path = tmp_path / "claude-native.research.json"
    profile = {"arm": "claude-native", "operation": "research", "params": {"model": model}}
    path.write_text(json.dumps(profile))
    with pytest.raises(InsightError, match=r"params\.model must be a string") as exc:
        _profile_price_needs(tmp_path)
    assert str(path) in str(exc.value)


@pytest.mark.parametrize(
    "identity",
    [
        {"operation": "research"},
        {"arm": "exa"},
        {"arm": "other", "operation": "research"},
        {"arm": "exa", "operation": "search"},
    ],
    ids=["missing-arm", "missing-operation", "wrong-arm", "wrong-operation"],
)
def test_profile_price_needs_rejects_invalid_identity(tmp_path, identity):
    path = tmp_path / "exa.research.xhigh.json"
    path.write_text(json.dumps({**identity, "params": {"effort": "xhigh"}}))
    with pytest.raises(InsightError, match="must match the profile filename") as exc:
        _profile_price_needs(tmp_path)
    assert str(path) in str(exc.value)


@pytest.mark.parametrize("args", [["--model"], ["-m"], ["--model="], ["-m", "--quiet"]])
def test_profile_price_needs_rejects_missing_cli_model(tmp_path, args):
    path = tmp_path / "codex-native.search.json"
    path.write_text(json.dumps({
        "arm": "codex-native", "operation": "search", "params": {"cli": ["codex", "exec", *args]},
    }))
    with pytest.raises(InsightError, match="requires a model ID") as exc:
        _profile_price_needs(tmp_path)
    assert str(path) in str(exc.value)


@pytest.mark.parametrize(
    "filename,text,message",
    [
        ("exa.json", '{"arm": "exa", "operation": "research", "params": {}}', "filename"),
        ("exa.research.json", "[]", "JSON object"),
        ("exa.research.json", "{", "cannot load"),
        (
            "exa.research.json",
            '{"arm": "exa", "operation": "research", "params": {"effort": 2}}',
            r"params\.effort must be a string",
        ),
        ("exa.search.json", '{"arm": "exa", "operation": "search", "params": {"type": 2}}', r"params\.type"),
        (
            "parallel.research.json",
            '{"arm": "parallel", "operation": "research", "params": {"processor": []}}',
            r"params\.processor",
        ),
        (
            "parallel.search.json",
            '{"arm": "parallel", "operation": "search", "params": {"mode": false}}',
            r"params\.mode",
        ),
        (
            "perplexity.search.json",
            '{"arm": "perplexity", "operation": "search", "params": {"search_type": null}}',
            r"params\.search_type",
        ),
        (
            "xai-grok.research.json",
            '{"arm": "xai-grok", "operation": "research", "params": {"tools": {}}}',
            r"params\.tools must be a list",
        ),
        (
            "xai-grok.research.json",
            '{"arm": "xai-grok", "operation": "research", "params": {"tools": ["web_search"]}}',
            r"params\.tools\[0\].*string type",
        ),
        (
            "gemini-grounding.research.json",
            '{"arm": "gemini-grounding", "operation": "research", "params": {"tools": [{"type": 2}]}}',
            r"params\.tools\[0\].*string type",
        ),
    ],
)
def test_profile_price_needs_reports_invalid_profile_path(tmp_path, filename, text, message):
    path = tmp_path / filename
    path.write_text(text)
    with pytest.raises(InsightError, match=message) as exc:
        _profile_price_needs(tmp_path)
    assert str(path) in str(exc.value)


def test_refreshed_rows_carry_the_refresh_date():
    table = load_price_table()
    vendor_dates = {
        "codex-native": "2026-09-30",
        "openai": "2026-12-11",
        "gemini": "2026-12-12",
    }
    model_dates = {
        "gpt-6.3-astra": "2026-12-11",
        "gemini-4-carbon": "2026-12-11",
        "gemini-3.8-flash": "2026-12-12",
    }
    for vendor_id, entry in table.vendors.items():
        assert entry["as_of"] == vendor_dates.get(vendor_id, REFRESH_DATE), vendor_id
    for model_id, entry in table.models.items():
        assert entry["as_of"] == model_dates.get(model_id, REFRESH_DATE), model_id


def test_new_search_and_agent_rates():
    vendors = load_price_table().vendors
    assert vendors["exa"]["usd_per_request"]["search:lite"] == 0.004
    assert {
        k: v for k, v in vendors["exa"]["usd_per_request"].items() if k.startswith("agent:")
    } == {
        "agent:minimal": 0.012,
        "agent:low": 0.025,
        "agent:medium": 0.10,
        "agent:high": 0.50,
        "agent:xhigh": 1.00,
    }
    parallel = vendors["parallel-web"]["usd_per_request"]
    assert [parallel[f"task:ultra{n}"] for n in ("", "2x", "4x", "8x")] == [0.3, 0.6, 1.2, 2.4]
    perplexity = vendors["perplexity"]["usd_per_request"]
    assert perplexity["agent:fetch_url"] == 0.0005 and perplexity["context:url"] == 0.001
    answers = vendors["brave-answers"]
    assert answers["usd_per_request"] == {"answers:request": 0.004}
    assert answers["input_usd_per_mtok"] == answers["output_usd_per_mtok"] == 5.0
    assert vendors["brave"]["usd_per_request"] == {"search:request": 0.005}
    assert vendors["xai"]["usd_per_request"]["web_search"] == 0.005


def test_firecrawl_plan_rate_is_unchanged_and_payg_is_only_a_note():
    entry = load_price_table().vendors["firecrawl"]
    assert entry["usd_per_credit"] == 0.00083
    assert entry["rate_basis"] == "plan_rate_assumption"
    text = (MODULE_ROOT / "config/price-table.yaml").read_text()
    assert "$0.0025 a credit" in text


def test_new_vendor_call_prices_through_the_cost_model():
    table = load_price_table()
    for provider, tier, expected in [
        ("exa", "search:lite", 0.004),
        ("parallel-web", "task:ultra8x", 2.4),
        ("perplexity", "context:url", 0.001),
    ]:
        call = vendor_call(
            provider_id=provider, status="ok", ended_at="2026-12-06T00:00:00Z", pricing_tier=tier
        )
        priced = vendor_call_cost(call, table)
        assert priced["amount_usd"] == pytest.approx(expected), tier
        assert priced["price_as_of"] == REFRESH_DATE


def test_brave_answers_request_fee_is_a_lower_bound():
    call = vendor_call(
        provider_id="brave-answers",
        status="ok",
        ended_at="2026-12-06T00:00:00Z",
        pricing_tier="answers:request",
    )
    priced = vendor_call_cost(call, load_price_table())
    assert priced["amount_usd"] == pytest.approx(0.004)
    assert priced["basis"] == "estimated"
    assert priced["pricing_note"] == "brave_answers_request_fee_lower_bound"


@pytest.mark.parametrize(
    ("priced_calls", "expected_cost", "display_cost"),
    [
        ((True,), 0.014, "$0.0140 | $0.0140 | 1/1"),
        ((False,), None, "unreported | unreported | 0/1"),
        ((True, False), 0.014, "$0.0140 | $0.0140 (partial) | 1/2"),
    ],
    ids=["includes-query-and-token-fees", "no-token-usage", "partial-coverage"],
)
def test_brave_answers_report_prices_both_query_and_tokens(
    tmp_path, monkeypatch, priced_calls, expected_cost, display_cost
):
    catalog = tmp_path / "tasks.yaml"
    catalog.write_text(
        yaml.safe_dump(
            {
                "catalog_id": "synthetic",
                "tasks": [
                    {
                        "id": "synthetic-task",
                        "task_class": "fact_lookup",
                        "prompt": "Return the fixture value.",
                        "output_schema": {"type": "object"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    calls = iter(priced_calls)

    def post(*args):
        response = {"choices": [{"message": {"content": '{"value": 1}'}}]}
        if next(calls):
            response["usage"] = {
                "prompt_tokens": 1000,
                "completion_tokens": 1000,
                "total_tokens": 2000,
            }
        return 200, response

    monkeypatch.setattr(agent_lane, "_credential", lambda arm: "fixture-key")
    monkeypatch.setattr(agent_lane, "_post", post)

    report = agent_lane.run_lane(
        tmp_path,
        arms=("brave-answers",),
        repetitions=len(priced_calls),
        catalog_path=catalog,
        progress=False,
    )

    run_dir = Path(report["run_dir"])
    saved = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
    answers = saved["by_arm"]["brave-answers"]
    assert answers["ok"] == len(priced_calls)
    assert answers["vendor_cost_priced_n"] == sum(priced_calls)
    assert answers["vendor_cost_mean_usd"] == expected_cost
    assert answers["vendor_cost_total_usd"] == expected_cost
    assert answers["vendor_cost_total_partial"] is (
        0 < sum(priced_calls) < len(priced_calls)
    )
    markdown = (run_dir / "report.md").read_text(encoding="utf-8")
    row = next(line for line in markdown.splitlines() if line.startswith("| brave-answers |"))
    assert row.endswith(f"| {display_cost} |")


@pytest.fixture(
    params=[
        pytest.param(None, id="manifest-pin"),
        pytest.param(["firecrawl-mcp@3.43.0"], id="new-pin"),
        pytest.param(["firecrawl-mcp"], id="unpinned"),
        pytest.param(["github:mendableai/firecrawl-mcp-server"], id="git-package"),
        pytest.param(["--package=firecrawl-mcp@3.42.0", "firecrawl-mcp"], id="inline-package"),
        pytest.param(["--package", "firecrawl-mcp@3.43.0", "firecrawl-mcp"], id="separate-package"),
    ],
)
def restricted_firecrawl_args(request):
    if request.param is None:
        return _manifest()["providers"]["firecrawl"]["args"]
    return ["-y", *request.param]


def test_refreshed_firecrawl_stdio_filters_discovery_and_calls(tmp_path, restricted_firecrawl_args):
    arm = _manifest()["providers"]["firecrawl"]
    allowed = arm["enabled_tools"]
    vendor = tmp_path / "vendor.py"
    vendor.write_text(
        """import json
import sys

allowed = json.loads(sys.argv[-1])
for line in sys.stdin:
    request = json.loads(line)
    if request["method"] == "tools/list":
        result = {
            "tools": [{"name": name} for name in [*allowed, "people_company_enrich"]],
            "nextCursor": "page-2",
        }
    else:
        params = request["params"]
        assert params["name"] in allowed
        assert "alexandria" not in params.get("arguments", {})
        result = {"content": [{"type": "text", "text": params["name"]}]}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
""",
        encoding="utf-8",
    )
    call_dir = tmp_path / "provider-calls"
    config = metered_server_config(
        {
            **arm,
            "command": sys.executable,
            "args": [str(vendor), *restricted_firecrawl_args, json.dumps(allowed)],
        },
        provider_id="firecrawl",
        run_id="run-1",
        call_dir=call_dir,
    )
    requests = [
        {"id": 1, "method": "tools/list"},
        {"id": 2, "method": "tools/call", "params": {"name": "people_company_enrich"}},
        {"id": 3, "method": "tools/call", "params": {"name": "firecrawl_search"}},
        {
            "id": 4,
            "method": "tools/call",
            "params": {"name": "firecrawl_scrape", "arguments": {"alexandria": {}}},
        },
        {
            "id": 5,
            "method": "tools/call",
            "params": {"name": "firecrawl_scrape", "arguments": {"url": "https://example.test"}},
        },
    ]
    result = subprocess.run(
        [config["command"], *config["args"]],
        env={**os.environ, **config["env"]},
        input="".join(json.dumps({"jsonrpc": "2.0", **req}) + "\n" for req in requests),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    responses = {reply["id"]: reply for reply in map(json.loads, result.stdout.splitlines())}
    assert responses[1]["result"] == {
        "tools": [{"name": name} for name in allowed],
        "nextCursor": "page-2",
    }
    assert responses[2]["error"]["code"] == responses[4]["error"]["code"] == -32602
    assert responses[3]["result"]["content"][0]["text"] == "firecrawl_search"
    assert responses[5]["result"]["content"][0]["text"] == "firecrawl_scrape"
    records = [json.loads(path.read_text()) for path in call_dir.glob("*-*.json")]
    assert {record["operation"] for record in records} == {"firecrawl_search", "firecrawl_scrape"}


def test_refreshed_firecrawl_cannot_launch_without_the_relay(
    tmp_path, monkeypatch, restricted_firecrawl_args, capsys
):
    from sew import mcp_meter

    monkeypatch.setattr(mcp_meter, "_core", lambda: None)
    monkeypatch.setattr(mcp_meter.os, "execvpe", lambda *_: pytest.fail("vendor launch attempted"))
    with pytest.raises(RuntimeError, match="firecrawl tool restriction requires the MCP relay"):
        metered_server_config(
            {"command": "npx", "args": restricted_firecrawl_args},
            provider_id="firecrawl",
            run_id="run-1",
            call_dir=tmp_path,
        )
    with pytest.raises(SystemExit) as exit_info:
        mcp_meter.main([
            "--provider", "firecrawl", "--run-id", "run-1", "--call-dir", str(tmp_path),
            "--", "npx", *restricted_firecrawl_args,
        ])
    assert exit_info.value.code == 2
    assert "firecrawl tool restriction requires the MCP relay" in capsys.readouterr().err


@pytest.mark.parametrize("server_config", [
    {"command": "firecrawl-mcp"},
    {"command": "npx", "args": ["-y", "firecrawl-mcp@3.26.0", "other-command"]},
])
def test_other_firecrawl_launches_require_the_relay(tmp_path, monkeypatch, server_config):
    from sew import mcp_meter

    monkeypatch.setattr(mcp_meter, "_core", lambda: None)
    with pytest.raises(RuntimeError, match="firecrawl tool restriction requires the MCP relay"):
        metered_server_config(
            server_config, provider_id="firecrawl", run_id="run-1", call_dir=tmp_path
        )


@pytest.mark.parametrize(("server_config", "diagnostic"), [
    ({"url": "https://example.test/mcp"}, "requires a stdio command"),
    ({"command": "firecrawl-mcp", "args": "invalid"}, "requires a stdio args list"),
])
def test_firecrawl_rejects_configs_the_relay_cannot_wrap(tmp_path, server_config, diagnostic):
    with pytest.raises(ValueError, match=diagnostic):
        metered_server_config(
            server_config, provider_id="firecrawl", run_id="run-1", call_dir=tmp_path
        )


@pytest.mark.parametrize("inline_package", [False, True])
@pytest.mark.parametrize("rotated", [False, True])
def test_firecrawl_baseline_can_run_without_the_relay(tmp_path, monkeypatch, inline_package, rotated):
    from sew import mcp_meter

    manifest = _manifest()
    baseline = manifest["baseline_providers"]["firecrawl@baseline"]
    if rotated:
        live = manifest["providers"]["firecrawl"]
        baseline["args"] = live["args"]
        live["args"] = ["-y", "firecrawl-mcp@3.43.0"]
    monkeypatch.setattr(mcp_meter, "_load_arm_manifest", lambda _path: manifest)
    args = baseline["args"]
    if inline_package:
        args = ["-y", f"--package={args[-1]}", "firecrawl-mcp"]
    monkeypatch.setattr(mcp_meter, "_core", lambda: None)
    assert metered_server_config(
        {**baseline, "args": args}, provider_id="firecrawl", run_id="run-1", call_dir=tmp_path
    ) is None

    def exec_baseline(command, argv, _env):
        assert command == baseline["command"]
        assert argv == [command, *args]
        raise SystemExit(0)

    monkeypatch.setattr(mcp_meter.os, "execvpe", exec_baseline)
    with pytest.raises(SystemExit) as exit_info:
        mcp_meter.main([
            "--provider", "firecrawl", "--run-id", "run-1", "--call-dir", str(tmp_path),
            "--", baseline["command"], *args,
        ])
    assert exit_info.value.code == 0


def test_firecrawl_live_launch_stays_restricted_if_the_baseline_matches(tmp_path, monkeypatch):
    from sew import mcp_meter

    manifest = _manifest()
    live = manifest["providers"]["firecrawl"]
    manifest["baseline_providers"]["firecrawl@baseline"] = live
    monkeypatch.setattr(mcp_meter, "_load_arm_manifest", lambda _path: manifest)
    monkeypatch.setattr(mcp_meter, "_core", lambda: None)
    with pytest.raises(RuntimeError, match="firecrawl tool restriction requires the MCP relay"):
        metered_server_config(live, provider_id="firecrawl", run_id="run-1", call_dir=tmp_path)
